import tempfile
import unittest
from pathlib import Path

from fleet.finish import parse_title, remove_material
from fleet.loop.work import sweep

NOW = 1_800_000_000
OLD = "2026-01-01T00:00:00Z"
TITLE = "finish / cleanup: do it"


def make(root, *paths):
    for path in paths:
        target = Path(root) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x")


def lookup(rows):
    return lambda prefix: [row for row in rows if row["title"].startswith(prefix)]


class FinishMaterialTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_parse_title(self):
        self.assertEqual(parse_title(TITLE), ("finish", "cleanup"))
        self.assertIsNone(parse_title("no feature here"))
        self.assertIsNone(parse_title(".. / y: z"))

    def test_removes_progress_evidence_and_last_spec(self):
        make(self.root, "roadmap/tickets/7/progress.md", ".work/evidence/finish/cleanup/a.png",
             ".work/specs/finish.md", ".work/operations.md")
        removed = remove_material(self.root, ".work", 7, TITLE, [{"number": 7, "state": "open", "title": TITLE}])
        self.assertEqual(len(removed), 3)
        self.assertFalse((self.root / "roadmap/tickets/7").exists())
        self.assertFalse((self.root / ".work/evidence/finish").exists())
        self.assertFalse((self.root / ".work/specs/finish.md").exists())
        self.assertTrue((self.root / ".work/operations.md").exists())

    def test_keeps_spec_while_a_sibling_is_open(self):
        make(self.root, ".work/evidence/finish/cleanup/a.png", ".work/evidence/finish/other/b.png", ".work/specs/finish.md")
        rows = [{"number": 8, "state": "open", "title": "finish / other: x"}]
        remove_material(self.root, ".work", 7, TITLE, rows)
        self.assertTrue((self.root / ".work/specs/finish.md").exists())
        self.assertTrue((self.root / ".work/evidence/finish/other/b.png").exists())
        self.assertFalse((self.root / ".work/evidence/finish/cleanup").exists())

    def test_unset_work_dir_touches_nothing(self):
        make(self.root, "roadmap/tickets/7/progress.md")
        self.assertEqual(remove_material(self.root, None, 7, TITLE, []), [])
        self.assertTrue((self.root / "roadmap/tickets/7/progress.md").exists())

    def test_sweep_deletes_old_closed_evidence_and_reports_strays(self):
        make(self.root, ".work/evidence/finish/cleanup/a.png", ".work/evidence/finish/new/b.png",
             ".work/evidence/finish/live/c.png", ".work/evidence/finish/unknown/d.png",
             ".work/specs/s.md", ".work/stray.log", ".work/operations.md")
        recent = "2027-01-15T07:59:00Z"
        rows = [{"title": TITLE, "state": "closed", "closed_at": OLD},
                {"title": "finish / new: x", "state": "closed", "closed_at": recent},
                {"title": "finish / live: x", "state": "open"}]
        now = 1_800_000_000  # 2027-01-15T08:00:00Z
        result = sweep(self.root, ".work", lookup(rows), now)
        self.assertEqual(result["removed"], [".work/evidence/finish/cleanup"])
        self.assertEqual(result["closed"], [".work/evidence/finish/cleanup", ".work/evidence/finish/new"])
        self.assertEqual(result["strays"], [".work/stray.log"])
        self.assertFalse((self.root / ".work/evidence/finish/cleanup").exists())
        for kept in ("new/b.png", "live/c.png", "unknown/d.png"):
            self.assertTrue((self.root / ".work/evidence/finish" / kept).exists())
        self.assertTrue((self.root / ".work/stray.log").exists())

    def test_sweep_without_act_only_reports(self):
        make(self.root, ".work/evidence/finish/cleanup/a.png")
        rows = [{"title": TITLE, "state": "closed", "closed_at": OLD}]
        result = sweep(self.root, ".work", lookup(rows), NOW, act=False)
        self.assertEqual((len(result["closed"]), result["removed"]), (1, []))
        self.assertTrue((self.root / ".work/evidence/finish/cleanup/a.png").exists())

    def test_sweep_keeps_evidence_when_any_match_is_open_or_tracking_is_unavailable(self):
        make(self.root, ".work/evidence/finish/cleanup/a.png", ".work/evidence/finish/unknown/b.png")

        def matches(prefix):
            if prefix == "finish / unknown:":
                raise OSError("tracking lookup unavailable")
            return [{"title": TITLE, "state": "closed", "closed_at": OLD},
                    {"title": "finish / cleanup: follow-up", "state": "open"}]

        result = sweep(self.root, ".work", matches, NOW)
        self.assertEqual((result["closed"], result["removed"], result["errors"]),
                         ([], [], ["tracking lookup unavailable"]))
        self.assertTrue((self.root / ".work/evidence/finish/cleanup/a.png").exists())
        self.assertTrue((self.root / ".work/evidence/finish/unknown/b.png").exists())

    def test_links_inside_the_project_do_not_redirect_a_deletion_either(self):
        make(self.root, ".work/evidence/other/cleanup/a.png", ".work/real-specs/finish.md")
        (self.root / ".work/evidence/finish").symlink_to(self.root / ".work/evidence/other")
        (self.root / ".work/specs").symlink_to(self.root / ".work/real-specs")
        rows = [{"title": TITLE, "state": "closed", "closed_at": OLD}]
        self.assertEqual(len(sweep(self.root, ".work", lookup(rows), NOW)["errors"]), 1)
        with self.assertRaises(OSError):
            remove_material(self.root, ".work", 7, TITLE, [])
        self.assertTrue((self.root / ".work/evidence/other/cleanup/a.png").exists())
        self.assertTrue((self.root / ".work/real-specs/finish.md").exists())

    def test_symlinked_parents_are_never_followed_out_of_the_project(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        make(outside.name, "cleanup/a.png", "specs/finish.md")
        (self.root / ".work/evidence").mkdir(parents=True)
        (self.root / ".work/evidence/finish").symlink_to(outside.name)
        rows = [{"title": TITLE, "state": "closed", "closed_at": OLD}]
        result = sweep(self.root, ".work", lookup(rows), NOW)
        self.assertEqual((result["removed"], len(result["errors"])), ([], 1))
        with self.assertRaises(OSError):
            remove_material(self.root, ".work", 7, TITLE, [])
        self.assertTrue((Path(outside.name) / "cleanup/a.png").exists())
