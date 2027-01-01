"""What setup, doctor and sign-in do on a computer that lacks something, and whom they give the key. Invented homes, no network."""
import os
import shutil
import subprocess
import sys
import unittest

from stand_in import KEY, ROOT, StandIn


class Setup(StandIn):
    def tool(self, name, script):
        """A program in place of the real one."""
        folder = self.home / "tools"
        folder.mkdir(exist_ok=True)
        (folder / name).write_text("#!/bin/sh\n" + script)
        (folder / name).chmod(0o755)

    def run_with_tools(self, *args, **env):
        env.setdefault("PATH", "%s:%s" % (self.home / "tools", os.environ["PATH"]))
        return self.beam(*args[1:], program=args[0], SHELL=env.pop("SHELL", "/bin/zsh"), **env)

    def setup_with_installer(self, script, code=0, **env):
        """beam setup, with a curl that gives this as the Process Discovery installer."""
        (self.home / "installer").write_text(script)
        self.tool("curl", 'echo "$*" >> "%s/calls"\ncase "$*" in *cli/install*) cat "%s/installer"; exit %d ;; esac\nexit 7\n' % (self.home, self.home, code))
        self.tool("claude", "exit 1\n")
        run = self.run_with_tools("setup", BEAM_CONFIG_DIR=str(self.home / "none"), **env)
        return run.stdout + run.stderr

    def test_half_an_installer_does_not_run(self):
        ran = self.home / "ran"
        whole = '#!/bin/sh\necho "key=${BEAM_API_KEY:-none}" > "%s"\n' % ran
        self.setup_with_installer(whole, BEAM_API_KEY=KEY)
        self.assertEqual(ran.read_text(), "key=none\n")
        call = [line for line in (self.home / "calls").read_text().splitlines() if "cli/install" in line][0]
        self.assertIn("--proto =https --proto-redir =https", call)
        for script, code in ((whole, 18), (whole + "if true; then\n", 0), ("", 0)):
            with self.subTest(script=script, code=code):
                ran.unlink(missing_ok=True)
                said = self.setup_with_installer(script, code)
                self.assertFalse(ran.exists())
                self.assertIn("did not arrive whole", said)

    def test_a_mac_without_the_developer_tools_gets_no_window(self):
        """There /usr/bin/python3 opens a window that offers to install them, and fails."""
        opened = self.home / "opened"
        path = self.path_without_python(uname='echo Darwin\n', **{"xcode-select": "exit 2\n"}, claude="exit 1\n", curl="exit 7\n")
        script = (ROOT / "beam/bin/beam").read_text().replace("/usr/bin/python3", str(self.home / "tools/python3"))
        copy = self.home / "copy/beam"
        (copy / "bin").mkdir(parents=True)
        for one in ("VERSION", "contracts", "internal", "install.sh"):
            (copy / one).symlink_to(ROOT / "beam" / one)
        (copy / "bin/beam").write_text(script)
        for name in ("mcp_proxy.py", "login_listener.py", "operation_manifest.py", "beam-launcher"):
            (copy / "bin" / name).symlink_to(ROOT / "beam/bin" / name)
        self.tool("python3", 'echo "$*" >> "%s"\nexit 1\n' % opened)
        self.saved.unlink()
        env = {"HOME": str(self.home), "PATH": path, "BEAM_CONFIG_DIR": str(self.home / "none"), "SHELL": "/bin/zsh"}
        for args, code in ((["manifest"], 1), (["models"], 1), (["agents", "deploy", "x.json"], 1), (["login", "app"], 1), (["doctor"], 3), (["mcp"], 0), (["setup"], 0), (["uninstall"], 0)):
            with self.subTest(args):
                (self.home / "x.json").write_text("{}")
                run = subprocess.run(["sh", str(copy / "bin/beam"), *args], cwd=self.home, text=True, capture_output=True, timeout=30, env=env)
                self.assertFalse(opened.exists(), opened.read_text() if opened.exists() else "")
                if code:
                    self.assertEqual(run.returncode, code, run.stdout + run.stderr)
                    self.assertIn("Python 3.8", run.stdout + run.stderr)

    def test_an_old_python_is_named(self):
        self.tool("python3", "exit 1\n")
        for args in (["manifest"], ["login", "app"], ["agent-builder", "models"]):
            with self.subTest(args):
                run = self.run_with_tools(*args, BEAM_CONFIG_DIR=str(self.home / "none"))
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn("Python 3.8", run.stderr)

    def test_a_computer_without_curl_is_told_so(self):
        """Some small Linux systems have none. The connection is not to blame."""
        path = self.path_without_python(python3='exec "%s" "$@"\n' % sys.executable)
        os.unlink(os.path.join(path, "curl"))
        run = self.beam("app", program="login", PATH=path, BEAM_CONFIG_DIR=str(self.home / "none"))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn("needs curl", run.stderr)

    def test_setup_says_when_it_cannot_write_the_path(self):
        (self.home / ".zshrc").mkdir()
        said = self.setup_with_installer("#!/bin/sh\n")
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', said)
        self.assertNotIn("beam on your PATH", said)

    def test_bash_on_a_mac_reads_another_file(self):
        for there, expected in (([], ".bash_profile"), ([".profile"], ".profile"), ([".profile", ".bash_profile"], ".bash_profile")):
            with self.subTest(there):
                for one in (".profile", ".bash_profile", ".bashrc"):
                    (self.home / one).unlink(missing_ok=True)
                for one in there:
                    (self.home / one).write_text("# mine\n")
                self.tool("uname", "echo Darwin\n")
                self.setup_with_installer("#!/bin/sh\n", SHELL="/bin/bash")
                self.assertIn(".local/bin", (self.home / expected).read_text())
                self.assertFalse((self.home / ".bashrc").exists())

    def test_doctor_says_which_beam_runs(self):
        for place, says in ((".local/bin", "[ok] on PATH"), ("elsewhere", "another program"), (None, "not on PATH")):
            with self.subTest(place):
                for one in (".local/bin", "elsewhere"):
                    (self.home / one).mkdir(parents=True, exist_ok=True)
                    (self.home / one / "beam").unlink(missing_ok=True)
                if place:
                    (self.home / place / "beam").write_text("#!/bin/sh\n")
                    (self.home / place / "beam").chmod(0o755)
                if place == "elsewhere":
                    (self.home / ".local/bin/beam").write_text("#!/bin/sh\n")
                    (self.home / ".local/bin/beam").chmod(0o755)
                self.tool("curl", "exit 7\n")
                self.tool("sleep", "exit 0\n")
                folders = [self.home / "tools", self.home / "elsewhere", self.home / ".local/bin"]
                # Without a beam of its own there, doctor goes by the folder of the program that runs.
                run = self.run_with_tools("doctor", PATH=":".join(map(str, folders)) + ":/usr/bin:/bin")
                self.assertIn(says, run.stdout)

    def test_doctor_knows_npms_own_command(self):
        """npm makes a link in its own folder, and runs beam by that link's target."""
        copy = self.home / "npm/lib/node_modules/@beam-ai/cli"
        copy.parent.mkdir(parents=True)
        shutil.copytree(ROOT / "beam", copy, ignore=shutil.ignore_patterns("__pycache__"))
        (self.home / "npm/bin").mkdir()
        (self.home / "npm/bin/beam").symlink_to(copy / "bin/beam")
        self.tool("curl", "exit 7\n")
        self.tool("sleep", "exit 0\n")
        run = subprocess.run([str(self.home / "npm/bin/beam"), "doctor"], cwd=self.home, text=True, capture_output=True, timeout=30,
                             env={"HOME": str(self.home), "BEAM_CONFIG_DIR": str(self.home / "none"), "PATH": "%s:%s:/usr/bin:/bin" % (self.home / "tools", self.home / "npm/bin")})
        self.assertIn("[ok] on PATH (%s)" % (self.home / "npm/bin"), run.stdout)

    def test_a_new_terminal_does_not_take_over_an_old_workspace(self):
        """A process number is used again. Here an old file has the number of this test, which starts beam."""
        (self.home / "config/sessions").mkdir()
        (self.home / "config/sessions" / ("shell-%d" % os.getpid())).write_text("BEAM_INSTANCE_ID=app\nBEAM_WORKSPACE_ID=old-workspace\n")
        self.assertNotIn("old-workspace", self.beam(program="workspace").stdout)
        env = {"BEAM_WORKSPACE_ID": "w"}
        self.saved.write_text(self.saved.read_text().replace("https://api.beamstudio.ai", "http://127.0.0.1:9"))
        self.beam("list", program="agents", BEAM_LOCAL_DEV="1", **env)
        self.beam("list", program="tasks", BEAM_LOCAL_DEV="1", **env)
        self.assertLessEqual(len(list((self.home / "config/sessions").iterdir())), 2)

    def test_without_a_sign_in_a_command_says_how(self):
        self.saved.unlink()
        for args in (["agents", "list"], ["tasks", "list"], ["views", "list"], ["agents", "get", "a"]):
            with self.subTest(args):
                run = self.beam(*args[1:], program=args[0])
                self.assertEqual(run.returncode, 3, run.stderr)
                self.assertIn("beam login", run.stderr)


if __name__ == "__main__":
    unittest.main()
