import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

_data = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_data.cleanup)
os.environ.setdefault("DATA_DIR", _data.name)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import config, extract, main, models, settings
from app.models import AWAITING_APPROVAL, Job, Match, get_session
from app.publishers import kometa


def _reset_db():
    models.Base.metadata.drop_all(models.engine)
    models.init_db()
    with get_session() as session:
        settings.apply(session)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.client = main.app.test_client()
        self.addCleanup(_reset_db)

    def test_saved_values_apply_and_secrets_are_never_returned(self):
        response = self.client.post("/api/settings", json={"values": {
            "LLM_MODEL": "gpt-x", "RADARR_API_KEY": "abcdef123456", "RADARR_URL": "http://radarr:7878/"}})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(config.LLM_MODEL, "gpt-x")
        self.assertEqual(config.RADARR_URL, "http://radarr:7878")
        self.assertNotIn("abcdef123456", response.get_data(as_text=True))
        secret = next(f for f in response.json["fields"] if f["name"] == "RADARR_API_KEY")
        self.assertEqual((secret["is_set"], secret["hint"]), (True, "…3456"))

    def test_blank_secret_keeps_value_and_reset_restores_default(self):
        self.client.post("/api/settings", json={"values": {"TMDB_API_KEY": "key-one-12345"}})
        self.client.post("/api/settings", json={"values": {"TMDB_API_KEY": ""}})
        self.assertEqual(config.TMDB_API_KEY, "key-one-12345")
        self.client.post("/api/settings", json={"reset": ["TMDB_API_KEY"]})
        self.assertEqual(config.TMDB_API_KEY, settings.DEFAULTS["TMDB_API_KEY"])

    def test_invalid_values_are_rejected_without_partial_saves(self):
        for values in ({"RADARR_URL": "radarr:7878"}, {"KOMETA_SYNC_MODE": "mirror"},
                       {"KOMETA_EXTRA_YAML": "tmdb_list: 1"}, {"KOMETA_EXTRA_YAML": "- a list"},
                       {"PUBLISH_ALL_TARGETS": ["plex"]}, {"LLM_MODEL": "x", "RADARR_URL": "bad"}):
            with self.subTest(values=values):
                self.assertEqual(self.client.post("/api/settings", json={"values": values}).status_code, 400)
        self.assertEqual(config.LLM_MODEL, settings.DEFAULTS["LLM_MODEL"])


class KometaTemplateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "config.yml").write_text("libraries:\n  Films:\n    collection_files:\n")
        self.addCleanup(patch.stopall)
        patch.object(config, "KOMETA_CONFIG_DIR", self.directory.name).start()
        patch.object(config, "KOMETA_LIBRARY", "Films").start()
        patch.object(config, "KOMETA_EXTRA_YAML", "template: {name: pin}").start()
        patch.object(config, "KOMETA_SYNC_MODE", "append").start()
        patch.object(config, "KOMETA_VISIBLE_SHARED", False).start()

    def test_template_settings_and_names_with_colons(self):
        kometa.create_collection("Cannes: Grand Prix", [{"tmdb_id": 1}, {"tmdb_id": 2}])
        data = yaml.safe_load((self.root / "collecta-cannes-grand-prix.yml").read_text())
        body = data["collections"]["Cannes: Grand Prix"]
        self.assertEqual(body["template"], {"name": "pin"})
        self.assertEqual((body["sync_mode"], body["visible_shared"]), ("append", False))
        self.assertEqual(body["tmdb_movie"], "1, 2")


class EvidenceTests(unittest.TestCase):
    def test_locates_line_and_rejects_paraphrased_quotes(self):
        text = "Top picks of 2026\n1. Wild Horse Nine — Martin McDonagh\n2. Sentimental Value (Joachim Trier)"
        self.assertEqual(extract.locate_evidence(text, "wild horse nine"), "1. Wild Horse Nine — Martin McDonagh")
        self.assertEqual(extract.locate_evidence(text, "Sentimental Value", "McDonagh's new film"),
                         "2. Sentimental Value (Joachim Trier)")
        self.assertEqual(extract.locate_evidence("Cría cuervos (1976)", "Cria Cuervos"), "Cría cuervos (1976)")
        self.assertEqual(extract.locate_evidence(text, "Nine"), "1. Wild Horse Nine — Martin McDonagh")
        self.assertEqual(extract.locate_evidence(text, "Heat"), "")


class MatchOriginTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.client = main.app.test_client()
        with get_session() as session:
            session.add(Job(id="j1", source_url="txt", content_type="pasted_text", list_name="L",
                            status=AWAITING_APPROVAL, source_text="My list:\n- Paris, Texas (1984)\n- Alien"))
            session.add(Match(job_id="j1", tmdb_id=1, title="Paris, Texas"))  # before evidence existed
        self.addCleanup(patch.stopall)
        patch.object(main.ingest, "ingest", return_value={
            "source_text": "Also great: The Shout by Skolimowski", "image_paths": []}).start()
        patch.object(main.extract, "extract_titles", return_value=[
            {"title": "The Shout", "year": 1978, "confidence": 0.9, "evidence": "made-up quote"}]).start()
        patch.object(main.tmdb, "match", return_value={"best": {
            "tmdb_id": 2, "title": "The Shout", "year": 1978, "poster_path": "", "overview": ""}, "alternates": []}).start()
        patch.object(main, "_job_queue").start()

    def test_old_and_imported_matches_show_their_source_line(self):
        source_id = self.client.post("/api/jobs/j1/import", json={"url": "https://example.com/b"}).json["import_id"]
        main._run_import(source_id)
        self.client.post("/api/jobs/j1/matches", json={"added": [{"tmdb_id": 3, "title": "Heat"}]})
        matches = {m["title"]: m for m in self.client.get("/api/jobs/j1").json["matches"]}
        self.assertEqual(matches["Paris, Texas"]["evidence"], "- Paris, Texas (1984)")
        self.assertEqual(matches["The Shout"]["evidence"], "Also great: The Shout by Skolimowski")
        self.assertEqual(matches["The Shout"]["source_label"], "https://example.com/b")
        self.assertTrue(matches["Heat"]["manual"])
        texts = self.client.get("/api/jobs/j1/source").json["sources"]
        self.assertEqual([t["text"][:7] for t in texts], ["My list", "Also gr"])


class PublishAllTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.client = main.app.test_client()
        with get_session() as session:
            session.add(Job(id="j1", source_url="u", list_name="L", status=AWAITING_APPROVAL))
        self.calls = []

    def _fake(self, target, status):
        return lambda job_id: (self.calls.append(target), (status, target + " detail"))[1]

    def test_runs_targets_in_order_and_skips_radarr_when_tmdb_fails(self):
        publishers = {"tmdb": self._fake("tmdb", "ok"), "radarr": self._fake("radarr", "ok"),
                      "kometa": self._fake("kometa", "ok")}
        with patch.dict(main._PUBLISHERS, publishers):
            response = self.client.post("/api/jobs/j1/publish-all")
        self.assertEqual((response.status_code, self.calls), (200, ["tmdb", "radarr", "kometa"]))

        self.calls.clear()
        publishers["tmdb"] = self._fake("tmdb", "error")
        with patch.dict(main._PUBLISHERS, publishers), \
                patch.object(config, "PUBLISH_ALL_TARGETS", ["tmdb", "radarr", "kometa"]):
            result = self.client.post("/api/jobs/j1/publish-all")
        self.assertEqual(result.status_code, 207)
        self.assertEqual(self.calls, ["tmdb", "kometa"])
        self.assertEqual([r["status"] for r in result.json["results"]], ["error", "skip", "ok"])

    def test_respects_configured_targets(self):
        with patch.dict(main._PUBLISHERS, {"kometa": self._fake("kometa", "ok")}), \
                patch.object(config, "PUBLISH_ALL_TARGETS", ["kometa"]):
            self.client.post("/api/jobs/j1/publish-all")
        self.assertEqual(self.calls, ["kometa"])


if __name__ == "__main__":
    unittest.main()
