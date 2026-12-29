"""Session → tmux pane mapping and the command that types into a pane."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agentlanes._tmux import CHUNK, Pane, census, pane_of, panes_from_cards, type_argv


def card(*urls: str) -> dict[str, object]:
    return {"name": "x", "supportedInterfaces": [{"url": u} for u in urls]}


def test_pane_of_decodes_pane_and_socket() -> None:
    assert pane_of("tmux://hazelbranch/defilang:0.0?pane=%2593&socket=%2Ftmp%2Ftmux-1008%2Fdefault") \
        == Pane("hazelbranch", "%93", "/tmp/tmux-1008/default")
    assert pane_of("tmux://h/t?pane=%251") == Pane("h", "%1", "")
    assert pane_of("tmux://h/t") is None, "no pane id: cannot target"
    assert pane_of("claude-sendmessage://h/robert/x") is None


def test_cards_map_cse_ids_to_panes_only_when_both_interfaces_exist() -> None:
    cards = [
        card("tmux://cedar/a:0.0?pane=%25314&socket=%2Ftmp%2Fs",
             "claude-sendmessage://cedar/robert/a",
             "claude-remote-control://session_016xA"),
        card("tmux://cedar/b:0.0?pane=%252"),  # not on Remote Control
        card("claude-remote-control://session_016xC"),  # no tmux
    ]
    assert panes_from_cards(cards) == {"cse_016xA": Pane("cedar", "%314", "/tmp/s")}


def test_type_argv_ssh_for_other_hosts_sh_for_this_one() -> None:
    p = Pane("cedar", "%3", "/tmp/tmux-1002/default")
    remote = type_argv(p, "hi", "ash")
    assert remote[0] == "ssh" and remote[-2] == "cedar"
    script = remote[-1]
    assert "tmux -S /tmp/tmux-1002/default send-keys -t %3 -l -- hi" in script
    assert script.endswith("send-keys -t %3 Enter")
    assert type_argv(p, "hi", "cedar")[:2] == ["sh", "-c"]
    assert "-S" not in type_argv(Pane("h", "%1"), "hi", "h")[2], "default socket"


def test_type_argv_types_keys_never_pastes() -> None:
    """A paste becomes `[Pasted text]`, sent wrapped in <pasted_content>: lines are typed
    in CHUNK-sized bursts, Ctrl+J between them, Enter only at the end."""
    script = type_argv(Pane("h", "%1"), "a\r\n" + "x" * (CHUNK * 2 + 1) + "\n\nb", "h")[2]
    assert "paste-buffer" not in script and "load-buffer" not in script
    assert script.count("-l -- ") == 5, "a, three chunks of x, b; the empty line types nothing"
    assert script.count("C-j") == 3 and script.count("Enter") == 1
    assert "x" * (CHUNK + 1) not in script


def _private_tmux(tmp_path: object, cmd: str) -> tuple[list[str], str]:
    import shutil
    import time

    import pytest
    if not shutil.which("tmux"):
        pytest.skip("no tmux")
    t = ["tmux", "-S", f"{tmp_path}/s"]
    subprocess.run([*t, "new-session", "-d", "-x", "80", "-y", "20", cmd], check=True)
    pane = subprocess.run([*t, "display", "-p", "#{pane_id}"], capture_output=True,
                          text=True, check=True).stdout.strip()
    time.sleep(0.3)  # else keys typed before `stty raw` are cooked by the tty
    return t, pane


def test_type_argv_really_types_into_a_tmux_pane(tmp_path: object) -> None:
    """Against a real, private tmux server whose pane records raw bytes: every character,
    Ctrl+J (LF) between lines, then Enter (CR) reach the pane."""
    import time
    want = "it's $HOME \"x\" -l\n" + "y" * (CHUNK + 5) + "\r"
    out = f"{tmp_path}/got"
    t, pane = _private_tmux(tmp_path, f"stty raw -echo -icrnl; dd bs=1 count={len(want)} of={out}")
    try:
        text = want[:-1]
        subprocess.run(type_argv(Pane("here", pane, f"{tmp_path}/s"), text, "here"), check=True)
        for _ in range(40):
            time.sleep(0.05)
            got = Path(out).read_bytes().decode() if Path(out).exists() else ""
            if len(got) == len(want):
                break
        assert got == want
    finally:
        subprocess.run([*t, "kill-server"], check=False)


def test_census_reads_the_json_cards() -> None:
    cmd = ["python3", "-c", ("import json; print(json.dumps([{'supportedInterfaces': ["
           "{'url': 'claude-remote-control://session_Z'}, {'url': 'tmux://h/t?pane=%257'}]}]))")]
    assert census(cmd) == {"cse_Z": Pane("h", "%7")}


CARDS = ("{'agents': [{'supportedInterfaces': [{'url': 'claude-remote-control://session_Z'}, "
         "{'url': 'tmux://h/t?pane=%257'}]}], 'errors': ['no channel: x']}")


def test_census_with_errors_exit_3_still_gives_its_cards() -> None:
    cmd = ["python3", "-c", f"import json, sys; print(json.dumps({CARDS})); sys.exit(3)"]
    assert census(cmd) == {"cse_Z": Pane("h", "%7")}


def test_census_that_failed_raises() -> None:
    cmd = ["python3", "-c", f"import json, sys; print(json.dumps({CARDS})); sys.exit(1)"]
    with pytest.raises(subprocess.CalledProcessError):
        census(cmd)


def _after_slash(tmp_path: object, footer: str) -> tuple[str, bytes]:
    """Type `/x` into a private pane whose screen ends with *footer*: what type_argv
    printed, and every byte the pane received."""
    import time
    out = f"{tmp_path}/got"
    t, pane = _private_tmux(tmp_path, f"stty raw -echo; printf 'dialog body\\r\\n{footer}'; "
                                      f"exec cat > {out}")
    try:
        r = subprocess.run(type_argv(Pane("here", pane, f"{tmp_path}/s"), "/x", "here"),
                           capture_output=True, text=True, check=True)
        time.sleep(0.3)  # the pane's `cat` writes what it got
        return r.stdout, Path(out).read_bytes()
    finally:
        subprocess.run([*t, "kill-server"], check=False)


def test_slash_command_dialog_is_shown_then_closed_with_escape(tmp_path: object) -> None:
    printed, got = _after_slash(tmp_path, "↑/↓ to navigate · enter to save · Esc to cancel")
    assert "dialog body" in printed
    assert got == b"/x\r\x1b"


def test_running_turn_is_never_escaped(tmp_path: object) -> None:
    printed, got = _after_slash(tmp_path, "⏵⏵ bypass permissions on · esc to interrupt")
    assert printed == ""
    assert got == b"/x\r"


def test_only_slash_commands_look_for_a_dialog() -> None:
    assert "capture-pane" not in type_argv(Pane("h", "%1"), "hi /cost", "h")[2]
    assert "capture-pane" in type_argv(Pane("h", "%1"), "/cost", "h")[2]
