import os
import tempfile
import unittest
from unittest.mock import patch

_data = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_data.cleanup)
os.environ.setdefault("DATA_DIR", _data.name)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import extract


class LLMFailureTests(unittest.TestCase):
    def test_llm_errors_are_not_reported_as_empty_results(self):
        with patch.object(extract._client.chat.completions, "create",
                          side_effect=RuntimeError("model_deprecated")):
            for list_mode in (True, False):
                with self.subTest(list_mode=list_mode), \
                        self.assertRaisesRegex(RuntimeError, "model_deprecated"):
                    extract.extract_titles("Paris, Texas (1984)", [], list_mode=list_mode)


if __name__ == "__main__":
    unittest.main()
