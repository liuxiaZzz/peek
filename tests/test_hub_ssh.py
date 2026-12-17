"""Run a real Hub against an isolated profile and a local SSH stand-in."""
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import peek_server as server


class SSHTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.config = self.home / "config"
        self.config.touch()
        env = patch.dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                         LOCALAPPDATA=str(self.home), PUBLIC=str(self.home / "public"),
                         PEEK_SSH_CONFIG=str(self.config), PEEK_CONFIG_DIR=str(self.home / "Private space"))
        env.start()
        self.addCleanup(env.stop)

    def test_askpass(self):
        public = self.home / "public" / "peek-askpass.cmd"
        public.parent.mkdir()
        public.write_text("unused")
        secret = 'test & ( ) " % $ ^ | !'
        with server._hub_ssh_env(secret) as env, server._hub_ssh_env("other") as second:
            helper = Path(env["SSH_ASKPASS"])
            self.assertNotEqual(str(helper), second["SSH_ASKPASS"])
            self.assertNotIn(secret, helper.read_text())
            if os.name == "nt":
                cmd = [os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe"), "/d", "/c", str(helper)]
            else:
                cmd = [str(helper)]
                for path in (helper, helper.parent):
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
            self.assertEqual(subprocess.check_output(cmd, env=env, text=True).rstrip("\r\n"), secret)
        self.assertFalse(helper.exists())
        self.assertEqual(public.read_text(), "unused")

    def test_permissions(self):
        for message, prompt, key in [
            ("Permission denied (publickey).", False, True),
            ("Permission denied (publickey,gssapi-with-mic).", False, True),
            ("Permission denied (publickey,password).", True, False),
            ("Permission denied (keyboard-interactive).", True, False),
            ("Permission denied reading config", False, False),
            ("Host key verification failed.", False, False), ("", False, False),
        ]:
            with self.subTest(message=message):
                res = server._hub_ssh_failure("lab", message)
                self.assertEqual(res["need_password"], prompt)
                self.assertEqual(res.get("code") == "KEY_ONLY", key)

    def test_conflicts_and_invalid_inputs(self):
        nested = self.home / "hosts"
        nested.write_text("Host= Other LAB\n  HostName old.invalid\n")
        self.config.write_text("Include hosts\nHost gpu-*\n  Port 2222\nHost *\n  ServerAliveInterval 30\n")
        for alias in ("lab", "gpu-1"):
            with self.assertRaises(server.HubSSHError) as caught:
                server._hub_check_alias(alias, "new.invalid", "alice", "2223")
            self.assertEqual(caught.exception.code, "ALIAS_CONFLICT")
        server._hub_check_alias("new", "new.invalid", "alice", "2223")
        for args in [("alice@server", "bob"), ("a@b@c",), ("-p",), ("alice@host#2222", "", "2345"),
                     ("host", "", "65536"), ("host", "", "0"), ("host", "login\nother"), ("host#abc",)]:
            with self.assertRaises(server.HubSSHError):
                server._hub_endpoint(*args)
        self.assertNotIn("-p", server._hub_ssh_args("lab", "")[0])
        self.assertIn("22", server._hub_ssh_args("lab#22", "")[0])

    @unittest.skipUnless(os.name == "posix", "The CLI and fake SSH run on POSIX")
    def test_hub_round_trip(self):
        # Record argv and run the remote shell locally. Replace the Python on
        # that end so setup never installs packages and no images are opened.
        ssh = self.home / "ssh"
        ssh.write_text(r"""#!/bin/sh
printf '%s' "$*" | tr '\n' ' ' >> "$HOME/args"
echo >> "$HOME/args"
for last do :; done
case "$*" in *keyonly.invalid*) echo 'Permission denied (publickey).' >&2; exit 255;; esac
exec /bin/sh -c "$last"
""")
        python = self.home / "test python"
        python.write_text(r"""#!/bin/sh
case "$1" in
  -c) echo "setup" ;;
  -u) read -r payload; echo DUSK_VIEW_READY; cat >/dev/null ;;
  *) exit 1 ;;
esac
""")
        ssh.chmod(0o700)
        python.chmod(0o700)
        env = dict(os.environ, PEEK_PYTHON=str(python), PATH=str(self.home) + os.pathsep + os.environ["PATH"])
        hub = subprocess.Popen([sys.executable, str(ROOT / "peek_server.py"), "--hub"], stdout=subprocess.PIPE,
                               cwd=self.home, text=True, env=env)
        try:
            ready = hub.stdout.readline().split()
            self.assertEqual(ready[0], "PEEK_HUB_READY")
            def api(action, **data):
                url = ready[1].replace("/?", "/api/hub/" + action + "?")
                with urlopen(url, json.dumps(data).encode() if data else None, timeout=10) as response:
                    return json.load(response)

            login = "alice@server.invalid"
            host = login + "#2222"
            target = host + ":/slides"
            self.assertEqual(api("connect", host=login, port=2222)["host"], host)
            self.assertTrue(api("open", target=target, pin=True)["ok"])
            state = api("state")
            self.assertEqual(state["pinned"]["target"], target)
            self.assertEqual(state["recent"][0]["target"], target)
            self.assertTrue(api("open", target=state["recent"][0]["target"])["ok"])
            self.assertTrue(api("ls", host=host, path=".")["ok"])
            self.assertIn("setup", api("setup", host=host)["log"])
            subprocess.run(["bash", str(ROOT / "peek"), "--setup", host], check=True, env=env,
                           stdout=subprocess.PIPE, timeout=15)
            calls = (self.home / "args").read_text().splitlines()
            self.assertEqual(len(calls), 5)
            for line in calls:
                self.assertIn("-p 2222", line)
                self.assertIn(login, line)
                self.assertNotIn("#2222", line)
            self.assertEqual(self.config.read_text(), "")
            saved = api("connect", host=login, alias="lab", port="2222", save_config=True)
            self.assertEqual(saved["host"], "lab")
            cfg = self.config.read_text()
            self.assertIn("Host lab\n  HostName server.invalid\n  User alice\n  Port 2222", cfg)
            self.assertEqual(api("connect", host="bob@new.invalid", alias="LAB", save_config=True)["code"],
                             "ALIAS_CONFLICT")
            self.assertEqual(self.config.read_text(), cfg)
            for action in ("connect", "setup", "open"):
                status = api(action, host="keyonly.invalid", target="keyonly.invalid:/slides")
                self.assertEqual(status["code"], "KEY_ONLY")
                self.assertFalse(status["need_password"])
        finally:
            hub.send_signal(signal.SIGINT)
            hub.wait(timeout=10)
            hub.stdout.close()


if __name__ == "__main__":
    unittest.main()
