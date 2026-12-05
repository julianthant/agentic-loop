import tempfile
import unittest
from pathlib import Path

from fleet.config import ConfigError, create_roadmap


class RoadmapFolderTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_creates_tickets_folder_when_ignored(self):
        (self.root / ".gitignore").write_text("__pycache__/\nroadmap/\n")
        self.assertEqual(create_roadmap(self.root), self.root / "roadmap")
        self.assertTrue((self.root / "roadmap" / "tickets").is_dir())
        create_roadmap(self.root)

    def test_refuses_without_gitignore(self):
        with self.assertRaisesRegex(ConfigError, "roadmap/"):
            create_roadmap(self.root)
        self.assertFalse((self.root / "roadmap").exists())

    def test_refuses_when_not_ignored(self):
        for text in ("__pycache__/\n", "roadmap/\n!roadmap/\n", "roadmaps/\n"):
            (self.root / ".gitignore").write_text(text)
            with self.subTest(text=text), self.assertRaises(ConfigError):
                create_roadmap(self.root)
        self.assertFalse((self.root / "roadmap").exists())

    def test_repository_ignores_roadmap(self):
        root = Path(__file__).resolve().parents[2]
        from fleet.config.roadmap import roadmap_ignored

        self.assertTrue(roadmap_ignored(root))
