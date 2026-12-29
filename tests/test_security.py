import os
import tempfile
import unittest
from pathlib import Path

from security import (
    PathSecurityError,
    ensure_skill_root,
    skill_entry,
    skill_reference,
    user_root,
    workspace_display_path,
    workspace_path,
)


class WorkspacePathTests(unittest.TestCase):
    def make_symlink(self, target, link, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation is not available: {exc}")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.users = self.base / "workspace" / "users"
        self.shared = self.base / "workspace" / "shared"
        self.personal = user_root(self.users, 123)

    def tearDown(self):
        self.temp.cleanup()

    def test_resolves_personal_and_shared_paths(self):
        personal_file = workspace_path("/workspace/report.txt", 123, self.users, self.shared)
        self.assertEqual(personal_file.name, "report.txt")
        self.assertTrue(os.path.samefile(personal_file.parent, self.personal))
        shared_file = workspace_path("/shared/result.csv", 123, self.users, self.shared)
        self.assertEqual(shared_file.name, "result.csv")
        self.assertTrue(os.path.samefile(shared_file.parent, self.shared))

    def test_rejects_parent_traversal(self):
        with self.assertRaises(PathSecurityError):
            workspace_path("/workspace/../../outside.txt", 123, self.users, self.shared)
        with self.assertRaises(PathSecurityError):
            workspace_path("/shared/../users/123/secret.txt", 123, self.users, self.shared)

    def test_rejects_symlink_escape_and_cross_user_symlink(self):
        other = user_root(self.users, 456)
        link = self.personal / "outside"
        self.make_symlink(self.base, link, directory=True)
        with self.assertRaises(PathSecurityError):
            workspace_path("/workspace/outside/secret", 123, self.users, self.shared)
        link.unlink()
        self.make_symlink(other, link, directory=True)
        with self.assertRaises(PathSecurityError):
            workspace_path("/workspace/outside/secret", 123, self.users, self.shared)

    def test_rejects_symlinked_user_root(self):
        self.make_symlink(self.personal, self.users / "789", directory=True)
        with self.assertRaises(PathSecurityError):
            workspace_path("/workspace/file.txt", 789, self.users, self.shared)

    def test_display_path_refuses_outside_path(self):
        with self.assertRaises(PathSecurityError):
            workspace_display_path(self.base, 123, self.users, self.shared)


class SkillPathTests(unittest.TestCase):
    def make_symlink(self, target, link, *, directory=False):
        try:
            link.symlink_to(target, target_is_directory=directory)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlink creation is not available: {exc}")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.skills = self.base / "skills"
        self.skills.mkdir()
        self.skill = self.skills / "demo"
        self.skill.mkdir()
        (self.skill / "SKILL.md").write_text("---\nname: demo\ndescription: test skill\n---\n", encoding="utf-8")
        (self.skill / "references").mkdir()
        (self.skill / "references" / "guide.md").write_text("safe", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_resolves_valid_skill_and_reference(self):
        path = skill_entry(self.skills, "demo", self.base)
        self.assertTrue(os.path.samefile(path, self.skill / "SKILL.md"))
        target = skill_reference(self.skill, Path("references/guide.md"))
        self.assertEqual(target.read_text("utf-8"), "safe")

    def test_rejects_symlinked_skill_file(self):
        outside = self.base / "outside.md"
        outside.write_text("secret", encoding="utf-8")
        (self.skill / "SKILL.md").unlink()
        self.make_symlink(outside, self.skill / "SKILL.md")
        self.assertIsNone(skill_entry(self.skills, "demo", self.base))

    def test_rejects_reference_symlink_escape(self):
        outside = self.base / "outside.md"
        outside.write_text("secret", encoding="utf-8")
        self.make_symlink(outside, self.skill / "references" / "escape.md")
        with self.assertRaises(PathSecurityError):
            skill_reference(self.skill, Path("references/escape.md"))

    def test_rejects_skills_root_symlink(self):
        outside = self.base / "external-skills"
        outside.mkdir()
        link = self.base / "linked-skills"
        self.make_symlink(outside, link, directory=True)
        with self.assertRaises(PathSecurityError):
            ensure_skill_root(link, self.base)


if __name__ == "__main__":
    unittest.main()
