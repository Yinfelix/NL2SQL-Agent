from pathlib import Path
import unittest

from nl2sql_agent.app.config import Settings
from nl2sql_agent.core.local_db_assets import LOCAL_DATABASE_DIR
from nl2sql_agent.paths import DATA_DIR, ROOT_DIR


class ProjectLayoutTestCase(unittest.TestCase):
    def test_data_paths_resolve_to_checkout(self) -> None:
        self.assertEqual(ROOT_DIR, Path(__file__).resolve().parents[1])
        self.assertEqual(DATA_DIR, ROOT_DIR / "data")
        self.assertEqual(LOCAL_DATABASE_DIR, DATA_DIR / "local_dbs")
        settings = Settings()
        for path in (
            settings.database_path,
            settings.ddl_path,
            settings.schema_metadata_path,
            settings.semantic_layer_path,
            settings.demo_questions_path,
        ):
            with self.subTest(path=path):
                self.assertTrue(path.is_file(), str(path))
