"""What beam uninstall and a repeated install take away: only what Beam put there. Invented homes, no network."""
import json
import os
import subprocess
import unittest

from stand_in import ROOT, StandIn


class Uninstall(StandIn):
    MINE = {"command": "/opt/homebrew/bin/lightbeam", "args": ["mcp"]}

    def setUp(self):
        super().setUp()
        self.tools, self.log = self.home / "tools", self.home / "log"
        self.tools.mkdir()
        for name in ("claude", "curl", "npm"):
            (self.tools / name).write_text('#!/bin/sh\necho "%s $*" >> "%s"\nexit 1\n' % (name, self.log))
            (self.tools / name).chmod(0o755)
        self.command = self.home / ".local/bin/beam"
        self.tree = self.home / ".config/beam-plugin/beam"

    def uninstall(self, **env):
        run = self.beam(program="uninstall", PATH="%s:%s" % (self.tools, os.environ["PATH"]), **env)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout), run.stderr

    def install(self):
        run = subprocess.run(["sh", str(ROOT / "beam/install.sh")], cwd=self.home, text=True, capture_output=True, timeout=60,
                             env={"HOME": str(self.home), "PATH": "%s:%s" % (self.tools, os.environ["PATH"]), "BEAM_CONFIG_DIR": str(self.home / "none")})
        self.assertTrue((self.tree / "bin/beam").exists(), run.stderr)
        return run.stderr

    def settings(self, where, entry):
        path = self.home / where
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"beam": entry, "other": {"command": "x"}}}))
        return path

    def test_a_server_of_their_own_called_beam_stays(self):
        for entry in (self.MINE, {"command": "npx", "args": ["my-beam"]}, {"url": "https://beam.example.org/mcp"}, {"command": str(self.command), "args": ["mcp"], "env": {"A": "b"}}):
            with self.subTest(entry):
                files = [self.settings(one, entry) for one in (".claude.json", ".cursor/mcp.json")]
                before = [f.read_text() for f in files]
                answer, said = self.uninstall()
                self.assertEqual([f.read_text() for f in files], before)
                for one in files:
                    self.assertIn(str(one), answer["kept"])
                    self.assertIn(str(one), said)
        self.assertNotIn("claude mcp remove", self.log.read_text() if self.log.exists() else "")

    def test_beams_own_entries_go(self):
        plugin = self.home / ".claude/plugins/cache/beam-run/beam/1/bin/beam"
        for command in (str(self.command), str(plugin), str(self.tree / "bin/beam"), str(ROOT / "beam/bin/beam")):
            for more in ({}, {"type": "stdio", "env": {}}):
                with self.subTest(command, more=more):
                    files = [self.settings(one, {"command": command, "args": ["mcp"], **more}) for one in ("work/.claude.json", ".cursor/mcp.json")]
                    self.uninstall(CLAUDE_CONFIG_DIR=str(self.home / "work"))
                    for one in files:
                        self.assertEqual(json.loads(one.read_text())["mcpServers"], {"other": {"command": "x"}})

    def test_an_entry_that_starts_their_own_script_stays(self):
        self.command.parent.mkdir(parents=True)
        self.command.write_text("#!/bin/sh\necho mine\n")
        cursor = self.settings(".cursor/mcp.json", {"command": str(self.command), "args": ["mcp"]})
        self.uninstall()
        self.assertIn("beam", json.loads(cursor.read_text())["mcpServers"])
        self.assertTrue(self.command.exists())

    def test_a_link_of_their_own_stays(self):
        self.command.parent.mkdir(parents=True)
        script = self.home / "bin/my-beam"
        script.parent.mkdir()
        script.write_text("#!/bin/sh\necho mine\n")
        for target in (script, self.home / "gone/my-beam"):
            with self.subTest(target):
                self.command.unlink(missing_ok=True)
                self.command.symlink_to(target)
                answer, said = self.uninstall()
                self.assertTrue(self.command.is_symlink())
                self.assertIn(str(self.command), said)
        self.command.unlink()
        self.command.symlink_to(ROOT / "beam/bin/beam")
        self.uninstall()
        self.assertFalse(self.command.is_symlink())

    def test_files_of_their_own_in_the_copy_are_kept(self):
        self.install()
        self.uninstall()
        self.assertFalse((self.home / ".config/beam-plugin").exists())
        self.install()
        (self.tree / "playbooks/mine.md").write_text("my own")
        (self.tree / "playbooks/get-oriented.md").write_text("changed by me")
        (self.tree / "bin/__pycache__").mkdir(exist_ok=True)
        (self.tree / "bin/__pycache__/x.pyc").write_text("x")
        answer, said = self.uninstall()
        self.assertFalse(self.tree.exists())
        kept, = (self.home / ".config/beam-plugin").iterdir()
        self.assertEqual({str(p.relative_to(kept)): p.read_text() for p in kept.rglob("*") if p.is_file()},
                         {"playbooks/mine.md": "my own", "playbooks/get-oriented.md": "changed by me"})
        self.assertIn(str(kept), said)

    def test_a_new_install_keeps_them_too(self):
        self.install()
        self.assertNotIn("kept", self.install())
        (self.tree / "a note.md").write_text("my own")
        (self.tree / "mine").symlink_to("/nowhere")
        said = self.install()
        kept, = [p for p in self.tree.parent.iterdir() if p.name != "beam"]
        self.assertEqual(sorted(p.name for p in kept.iterdir()), ["a note.md", "mine"])
        self.assertIn(str(kept), said)
        self.assertFalse((self.tree / "a note.md").exists())

    def test_a_copy_that_says_nothing_about_its_files_is_kept_whole(self):
        """An install from before the list."""
        self.tree.mkdir(parents=True)
        (self.tree / "mine").write_text("my own")
        answer, said = self.uninstall()
        self.assertEqual((self.tree / "mine").read_text(), "my own")
        self.assertIn(str(self.tree), said)
        said = self.install()
        kept, = [p for p in self.tree.parent.iterdir() if p.name != "beam"]
        self.assertEqual((kept / "mine").read_text(), "my own")
        self.assertIn(str(kept), said)

    def test_a_checkout_in_that_place_stays(self):
        for kind in ("link", "clone"):
            with self.subTest(kind):
                self.tree.parent.mkdir(parents=True, exist_ok=True)
                source = self.home / "src"
                source.mkdir(exist_ok=True)
                (source / "mine").write_text("my own")
                if kind == "link":
                    self.tree.symlink_to(source)
                else:
                    self.tree.unlink()
                    (self.tree / ".git").mkdir(parents=True)
                    (self.tree / "mine").write_text("my own")
                self.uninstall()
                self.assertEqual((self.tree / "mine").read_text(), "my own")


if __name__ == "__main__":
    unittest.main()
