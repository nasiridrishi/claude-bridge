from ccbridge.launcher import claude_command, keep_awake_prefix, main, session_env, tmux_plan


def test_bad_names_are_refused(capsys):
    assert main(["bad name"]) == 2
    assert main([]) == 2
    assert "usage" in capsys.readouterr().err


def test_command_and_env():
    assert claude_command("/c", "web", ["--model", "x"]) == ["/c", "--dangerously-load-development-channels", "server:ccb", "-n", "web", "--model", "x"]
    assert session_env("web", {"CCB_PERMISSION_RELAY": "1", "OTHER": "x"}) == {"CCB_SESSION": "web", "CCB_PERMISSION_RELAY": "1"}


def test_keep_awake():
    yes = lambda name: f"/usr/bin/{name}"  # noqa: E731
    assert keep_awake_prefix("darwin", yes) == ["caffeinate", "-i"]
    assert keep_awake_prefix("linux", yes)[0] == "systemd-inhibit"
    assert keep_awake_prefix("linux", lambda n: None) == []
    assert keep_awake_prefix("win32", yes) == []


def test_tmux_plan():
    steps = tmux_plan("tmux", "web", ["claude"], {"CCB_SESSION": "web"}, "/w", exists=False, inside_tmux=False)
    assert steps[0] == ["tmux", "new-session", "-d", "-s", "ccb-web", "-c", "/w", "-e", "CCB_SESSION=web", "claude"]
    assert steps[1] == ["tmux", "attach-session", "-t", "=ccb-web"]
    assert tmux_plan("tmux", "web", ["claude"], {}, "/w", exists=True, inside_tmux=True) == [["tmux", "switch-client", "-t", "=ccb-web"]]
