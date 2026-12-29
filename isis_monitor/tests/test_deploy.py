"""The service's files in deploy/, and the README's steps for installing them."""
import configparser
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
WRAPPER = ROOT / "deploy" / "isis-monitor"
SECTION = re.search(r"^### Running as a service.*?(?=^### )", (ROOT / "README.md").read_text(), re.M | re.S)[0]


def shell(*argv):
    return pytest.param(argv, id=" ".join(argv), marks=pytest.mark.skipif(not shutil.which(argv[0]), reason=f"no {argv[0]}"))


SHELLS = [shell("sh"), shell("dash"), shell("busybox", "sh")]


@pytest.fixture
def installed(tmp_path):
    """run(shell, *arguments, user=...) runs the wrapper as installed under
    tmp_path, with stubs that print how it called sudo and the venv's command."""
    wrapper = tmp_path / "isis-monitor"
    source = WRAPPER.read_text()
    assert "monitor=/opt/isis-beam-monitor\n" in source
    wrapper.write_text(source.replace("monitor=/opt/isis-beam-monitor\n", f"monitor='{tmp_path}'\n"))
    for stub, script in (("bin/id", 'echo "$STUB_USER"'), ("bin/sudo", 'printf "<%s>" sudo "$@"'),
                         (".venv/bin/isis-monitor", 'pwd; printf "<%s>" "$@"')):
        path = tmp_path / stub
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{script}\n")
        path.chmod(0o755)

    def run(sh, *args, user="isis-monitor"):
        env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "STUB_USER": user}
        return subprocess.run([*sh, str(wrapper), *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return run


@pytest.mark.parametrize("sh", SHELLS)
def test_the_wrapper_runs_the_venvs_command_as_the_daemons_user(installed, tmp_path, sh):
    config = "</etc/isis-beam-monitor/config.ini>"
    for args, expected in ((["status"], f"<status>{config}"), (["status", "--json"], f"<status>{config}<--json>"),
                           (["reconnect"], f"<reconnect>{config}"), (["config"], f"<config>{config}"),
                           (["stop", "--help"], f"<stop>{config}<--help>")):
        assert installed(sh, *args).stdout == f"{tmp_path}\n{expected}"  # from the checkout, not the caller's directory
    # Anyone else, even root, runs it again as that user, its arguments untouched.
    for user in ("max", "root"):
        assert installed(sh, "status", "a b", user=user).stdout == (
            f"<sudo><-u><isis-monitor><--><{tmp_path / 'isis-monitor'}><status><a b>")


@pytest.mark.parametrize("sh", SHELLS)
@pytest.mark.parametrize("args", [[], ["daemon"], ["-v"], ["status; id"], [""]])
def test_the_wrapper_refuses_anything_else_before_sudo(installed, sh, args):
    run = installed(sh, *args, user="max")
    assert (run.returncode, run.stdout) == (2, "") and run.stderr.startswith("usage: isis-monitor status")


@pytest.mark.parametrize("sh", SHELLS)
def test_the_wrapper_gives_its_version_and_usage_without_sudo(installed, sh):
    assert installed(sh, "--version", user="max").stdout == f"{os.getcwd()}\n<--version>"  # no config
    for flag in ("-h", "--help"):
        run = installed(sh, flag, user="max")
        assert (run.returncode, run.stderr) == (0, "") and run.stdout.startswith("usage: isis-monitor status")


def test_the_unit_wrapper_and_readme_agree():
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str
    unit.read(ROOT / "deploy" / "isis-beam-monitor.service")
    service = unit["Service"]
    wrapper = dict(re.findall(r"^(monitor|config|user)=(\S+)$", WRAPPER.read_text(), re.M))
    assert service["User"] == wrapper["user"] and service["WorkingDirectory"] == wrapper["monitor"]
    assert service["ExecStart"] == f"{wrapper['monitor']}/.venv/bin/isis-monitor daemon {wrapper['config']}"
    assert service["ProtectHome"] == "yes" and service["ReadWritePaths"] == str(Path(wrapper["config"]).parent)
    assert WRAPPER.stat().st_mode & stat.S_IXUSR

    for text in (f"/ISIS_Beam_Monitor {wrapper['monitor']}\n", f"/usr/sbin/nologin {wrapper['user']}\n",
                 f"-m 700 -o {wrapper['user']} -g {wrapper['user']} {service['ReadWritePaths']}\n", f"sudoedit {wrapper['config']}\n",
                 f"chown -Rh {wrapper['user']}: {service['ReadWritePaths']}\n",
                 f"db_path = /var/lib/{service['StateDirectory']}/", f"socket_path = /run/{service['RuntimeDirectory']}/",
                 f"lock_file = /run/{service['RuntimeDirectory']}/", f"file = /var/log/{service['LogsDirectory']}/"):
        assert text in SECTION, text


@pytest.mark.parametrize("sh", [shell("bash"), shell("fish")])
def test_the_readmes_commands_parse_in_either_shell(sh):
    """fish -n refuses a bare VAR=value and a heredoc, but not `VAR=value command`, nor $(...), which fish before 3.4 lacks."""
    blocks = [re.sub(r"^ +", "", b, flags=re.M) for b in re.findall(r"^ *```bash\n(.*?)^ *```$", SECTION, re.M | re.S)]
    assert len(blocks) > 10
    for block in blocks:
        assert "$(" not in block
        run = subprocess.run([*sh, "-n"], input=block, capture_output=True, text=True)
        assert (run.returncode, run.stderr) == (0, ""), block
