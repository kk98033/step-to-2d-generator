"""Uploaded models may live outside the application source directory."""
import tempfile
import unittest
from pathlib import Path

from web_app.backend.stress_test_service import StressTestService


class FixturePathTests(unittest.TestCase):
    def test_external_stores_list_and_resolve_uploaded_and_derived_models(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo, models, output = root/"source", root/"data/models", root/"data/output"
            repo.mkdir()
            upload = models/"_users/admin/job/model.step"
            part = output/"model_batch/_parts/part.stp"
            for path in (upload, part):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ISO-10303-21;")
            service = StressTestService(repo, output, models)
            catalog = service.fixture_catalog()
            self.assertEqual({f["storage_root"] for f in catalog}, {"models", "output"})
            self.assertEqual({f["source"] for f in catalog}, {"uploaded", "derived_part"})
            self.assertEqual({Path(service.resolve_fixture(f["id"])["path"]) for f in catalog},
                             {upload.resolve(), part.resolve()})
            with self.assertRaises(ValueError):
                service.resolve_fixture("../../outside")

    def test_existing_in_repo_paths_stay_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            model = repo/"models/example.stp"
            model.parent.mkdir()
            model.write_text("ISO-10303-21;")
            service = StressTestService(repo, repo/"output", model.parent)
            fixture = service.fixture_catalog()[0]
            self.assertEqual(fixture["relative_path"], "models/example.stp")
            self.assertEqual(fixture["storage_root"], "repo")
            self.assertEqual(Path(service.resolve_fixture(fixture["id"])["path"]), model.resolve())

    def test_symlink_outside_store_is_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            models = root/"models"
            models.mkdir()
            outside = root/"private.stp"
            outside.write_text("ISO-10303-21;")
            try:
                (models/"escape.stp").symlink_to(outside)
            except OSError:
                self.skipTest("Symlink creation is not permitted")
            self.assertEqual(StressTestService(root/"source",root/"output",models).fixture_catalog(), [])


if __name__ == "__main__": unittest.main()
