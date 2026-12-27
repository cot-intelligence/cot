"""The app's cot opens the cot CLI for what is not its own command."""

from __future__ import annotations

import os
import pty
import subprocess
import sys
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[2] / "bridge" / "cot"


@pytest.fixture
def cot(tmp_path):
    """Runs the bridge in an empty home, at a terminal or in a pipe."""

    def run(*args: str, terminal: bool = False) -> str:
        env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}/bin:/usr/bin:/bin"}
        command = [sys.executable, str(BRIDGE), *args]
        if not terminal:
            done = subprocess.run(command, env=env, input="", capture_output=True, text=True, timeout=20)
            return done.stdout + done.stderr
        ours, theirs = pty.openpty()
        with subprocess.Popen(command, env=env, stdin=theirs, stdout=theirs, stderr=theirs):
            os.close(theirs)
            out = b""
            # Linux reports the end of a terminal as an error.
            try:
                while chunk := os.read(ours, 4096):
                    out += chunk
            except OSError:
                pass
        os.close(ours)
        return out.decode()

    return run


def _install_cli(home: Path, body: str = 'echo "CLI:$*"') -> None:
    (home / "bin").mkdir()
    cli = home / "bin" / "cot-cli"
    cli.write_text(f"#!/bin/sh\n{body}\n")
    cli.chmod(0o755)


def test_without_the_cli_nothing_changes(cot):
    assert "Usage:" in cot(terminal=True)
    assert "Usage:" in cot("--help")


def test_what_is_not_ours_opens_the_cli(cot, tmp_path):
    _install_cli(tmp_path)
    assert cot(terminal=True).strip() == "CLI:"
    assert cot("--global", "--json").strip() == "CLI:--global --json"
    assert cot("show", "a b").strip() == "CLI:show a b"


def test_our_own_commands_stay_here(cot, tmp_path):
    _install_cli(tmp_path)
    assert '"endpoint"' in cot("status")
    assert "Usage:" in cot("hook")
    assert "Unknown source" in cot("hook", "nosuch")


def test_the_cli_can_read_our_usage(cot, tmp_path):
    _install_cli(tmp_path)
    assert "cot status" in cot()


def test_an_unknown_command_does_not_go_round_in_circles(cot, tmp_path):
    _install_cli(tmp_path, f'exec "{sys.executable}" "{BRIDGE}" "$@"')
    assert "Usage:" in cot("nosuch")


def test_a_broken_cli_does_not_hide_our_usage(cot, tmp_path):
    _install_cli(tmp_path)
    (tmp_path / "bin" / "cot-cli").write_text("#!/no/such/program\n")
    assert "Usage:" in cot("--help")
