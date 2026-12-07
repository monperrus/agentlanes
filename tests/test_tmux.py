"""Session → tmux pane mapping and the command that types into a pane."""

from __future__ import annotations

import subprocess

from ccrtui._tmux import Pane, census, pane_of, panes_from_cards, type_argv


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
    remote = type_argv(p, "ash")
    assert remote[0] == "ssh" and remote[-2] == "cedar"
    script = remote[-1]
    assert "tmux -S /tmp/tmux-1002/default load-buffer" in script
    assert "paste-buffer -p -d" in script and "-t %3" in script
    assert script.endswith("send-keys -t %3 Enter")
    assert type_argv(p, "cedar")[:2] == ["sh", "-c"]
    assert "-S" not in type_argv(Pane("h", "%1"), "h")[2], "default socket"


def test_type_argv_really_types_into_a_tmux_pane(tmp_path: object) -> None:
    """Against a real, private tmux server: the text and Enter reach the pane."""
    import shutil
    import time

    import pytest
    if not shutil.which("tmux"):
        pytest.skip("no tmux")
    sock = f"{tmp_path}/s"
    t = ["tmux", "-S", sock]
    subprocess.run([*t, "new-session", "-d", "-x", "80", "-y", "10", "cat"], check=True)
    try:
        pane = subprocess.run([*t, "display", "-p", "#{pane_id}"], capture_output=True,
                              text=True, check=True).stdout.strip()
        subprocess.run(type_argv(Pane("here", pane, sock), "here"), input="it's $HOME \"x\"",
                       text=True, check=True)
        time.sleep(0.3)
        shown = subprocess.run([*t, "capture-pane", "-p", "-t", pane], capture_output=True,
                               text=True, check=True).stdout
        assert shown.count("it's $HOME \"x\"") == 2, "typed, Enter, echoed back by cat"
    finally:
        subprocess.run([*t, "kill-server"], check=False)


def test_census_reads_the_json_cards() -> None:
    cmd = ["python3", "-c", ("import json; print(json.dumps([{'supportedInterfaces': ["
           "{'url': 'claude-remote-control://session_Z'}, {'url': 'tmux://h/t?pane=%257'}]}]))")]
    assert census(cmd) == {"cse_Z": Pane("h", "%7")}
