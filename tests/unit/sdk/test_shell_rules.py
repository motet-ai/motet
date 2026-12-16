"""
Motet - Shell command rules tests: the split, the patterns and the verdict

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    ``motet_sdk.shell_rules`` is the one matcher the platform and the
    device hold a ``core.device_shell`` command to. These tests pin:

    - the split: every simple command of a list, pipeline, subshell, loop or
      substitution, with assignments and plain wrappers stripped;
    - what forces a prompt: substitution, ``eval``, a shell with ``-c``, a
      program that runs a command from its arguments (``xargs``, the
      terminal multiplexers, ``script``, ``ssh``, ...), a function
      definition, a program name that is not plain text, and a line the
      parser cannot read;
    - patterns: word by word, ``*`` within a word, a last ``*`` for any
      further words, a first word matched against the program's base name;
    - the verdict: each subcommand must pass, deny beats approve beats ask
      beats allow, a forced prompt asks unless a rule denies, and "always
      allow" suggests a pattern only where the default asked.

Usage:
    pytest tests/unit/sdk/test_shell_rules.py -q
"""

from __future__ import annotations

import pytest

from motet_sdk.link.device_home import check_exec_deny
from motet_sdk.shell_rules import (
    FORCED_EVAL, FORCED_FUNCTION, FORCED_NAME, FORCED_SUBSTITUTION, FORCED_UNREADABLE, CommandRule, Effect, evaluate,
    pattern_matches, split_command, suggested_pattern, validate_pattern,
)


def _texts(command: str) -> list:
    return [sub.text for sub in split_command(command).subcommands]


@pytest.mark.parametrize("command, expected", [
    ("git status", ["git status"]),
    ("git add -A && git commit -m 'a b' || echo failed; ls\npwd", ["git add -A", "git commit -m a b", "echo failed",
                                                                    "ls", "pwd"]),
    ("cat x | grep y | wc -l", ["cat x", "grep y", "wc -l"]),
    ("(cd sub && make) &", ["cd sub", "make"]),
    ("for f in *.py; do rm -rf \"$f\"; done", ["rm -rf $f"]),
    ("FOO=1 BAR=2 time nice -n 5 timeout 30 nohup npm test", ["npm test"]),
    ("/usr/bin/env -u HOME FOO=1 command exec sudo -u root stdbuf -oL git push", ["git push"]),
    ("a=1", []),
])
def test_every_simple_command_is_found_in_order_without_wrappers(command: str, expected: list) -> None:
    assert _texts(command) == expected


@pytest.mark.parametrize("command, reason", [
    ("echo $(whoami)", FORCED_SUBSTITUTION),
    ("echo `whoami`", FORCED_SUBSTITUTION),
    ("diff <(ls a) <(ls b)", FORCED_SUBSTITUTION),
    ("eval ls", FORCED_EVAL),
    ("f() { rm -rf /; }; f", FORCED_FUNCTION),
    ("$CMD arg", FORCED_NAME),
    ("echo 'unterminated", FORCED_UNREADABLE),
])
def test_what_forces_a_prompt(command: str, reason: str) -> None:
    assert reason in split_command(command).forced


@pytest.mark.parametrize("command", ["sh -c 'git push'", "bash -lc 'git push'", "/bin/zsh -ec x", "dash -c x",
                                     "bash -o pipefail -c 'git push'", "env bash -c 'git push'"])
def test_a_shell_run_with_c_forces_a_prompt(command: str) -> None:
    assert any("-c" in reason for reason in split_command(command).forced)


@pytest.mark.parametrize("command", [
    "xargs git push < refs", "find . -name '*.py' -exec rm {} \\;", "env -S 'git push'", "watch git status",
    "tmux -S ./s new-session -d 'git push --force'", "tmux -S ./s send-keys -t 0 'git push' Enter", "tmux ls",
    "nohup tmux new -d x", "/usr/bin/screen -dmS s git push", "dtach -n ./sock git push", "abduco -n s git push",
    "script -q /dev/null git push", "script -c 'git push' log", "ssh localhost git push", "flock ./lock git push",
    "su -c 'git push' me", "systemd-run --user git push", "at now < job", "sandbox-exec -n no-network git push",
    "caffeinate -i git push", "arch -x86_64 git push", "unshare -r git push", "taskset -c 0 git push",
])
def test_a_program_that_runs_a_command_from_its_arguments_forces_a_prompt(command: str) -> None:
    assert any("built from its input or arguments" in reason for reason in split_command(command).forced)


def test_arch_alone_only_prints_the_architecture() -> None:
    assert split_command("arch").forced == ()


def test_a_command_hidden_in_a_multiplexer_asks_where_the_deny_cannot_see_it() -> None:
    deny = [CommandRule("git push *", Effect.DENY)]
    assert evaluate("tmux -S ./s new-session -d 'git push --force'", deny).effect is Effect.ASK
    assert evaluate("tmux -S ./s send-keys -t 0 'git push' Enter", deny).effect is Effect.ASK
    assert evaluate("tmux kill-server", [CommandRule("tmux *", Effect.DENY)]).effect is Effect.DENY


def test_a_deny_reaches_through_every_wrapper() -> None:
    deny = [CommandRule("git push *", Effect.DENY)]
    for command in ("env git push", "command git push", "exec git push", "sudo git push", "nohup git push &",
                    "xcrun git push", "xcrun -sdk macosx git push"):
        assert evaluate(command, deny).effect is Effect.DENY, command


def test_a_shell_running_a_script_does_not_force_a_prompt() -> None:
    assert split_command("bash ./build.sh --release").forced == ()


def test_commands_inside_a_substitution_are_held_to_the_rules_too() -> None:
    verdict = evaluate("echo $(rm -rf /tmp/x)", [CommandRule("rm -rf *", Effect.DENY)])
    assert verdict.effect is Effect.DENY and verdict.denied_by().subcommand.text == "rm -rf /tmp/x"


@pytest.mark.parametrize("pattern, words, matches", [
    ("git status", ["git", "status"], True),
    ("git status", ["git", "status", "-s"], False),
    ("git push *", ["git", "push"], True),
    ("git push *", ["git", "push", "origin", "main"], True),
    ("git push *", ["git", "pushx"], False),
    ("*", ["anything", "at", "all"], True),
    ("rm *", ["/bin/rm", "-rf", "x"], True),
    ("/usr/bin/rm *", ["rm", "x"], False),
    ("pytest *.py", ["pytest", "test_a.py"], True),
    ("'git' 'commit' *", ["git", "commit", "-m", "x"], True),
])
def test_patterns_match_word_by_word(pattern: str, words: list, matches: bool) -> None:
    assert pattern_matches(pattern, words) is matches


def test_each_subcommand_must_pass_and_the_strictest_wins() -> None:
    rules = [CommandRule("git status", Effect.ALLOW, "person"), CommandRule("git push *", Effect.ASK, "person"),
             CommandRule("git push *", Effect.APPROVE, "organization"), CommandRule("rm -rf *", Effect.DENY)]
    assert evaluate("git status", rules).effect is Effect.ALLOW
    assert evaluate("git status && git push", rules).effect is Effect.APPROVE
    assert evaluate("git push; rm -rf build", rules).effect is Effect.DENY
    assert evaluate("ls", rules).effect is Effect.ALLOW  # no rule: the default


def test_a_forced_prompt_asks_unless_a_rule_denies() -> None:
    allow_all = [CommandRule("*", Effect.ALLOW)]
    assert evaluate("eval ls", allow_all).effect is Effect.ASK
    assert evaluate("eval ls", [CommandRule("eval *", Effect.DENY)]).effect is Effect.DENY


def test_always_allow_suggests_a_pattern_only_where_the_default_asked() -> None:
    unsandboxed = evaluate("git commit -m 'x y' && npm test -- --watch=false && ls -la", [], default=Effect.ASK)
    assert unsandboxed.effect is Effect.ASK
    assert unsandboxed.suggested_patterns() == ("git commit *", "npm test *", "ls *")
    asked_by_rule = evaluate("git push", [CommandRule("git push *", Effect.ASK)], default=Effect.ASK)
    assert asked_by_rule.suggested_patterns() == ()  # allowing would not stop the rule's prompt
    forced = evaluate("echo $(date)", [], default=Effect.ASK)
    assert forced.suggested_patterns() == ()
    assert evaluate("ls", []).suggested_patterns() == ()  # nothing asks


def test_a_suggested_pattern_names_the_program_and_its_subcommand() -> None:
    assert suggested_pattern(["/usr/bin/git", "push", "origin"]) == "git push *"
    assert suggested_pattern(["ls", "-la"]) == "ls *"
    assert suggested_pattern(["my tool", "x"]) == "'my tool' x *"


@pytest.mark.parametrize("bad", ["", "   ", "a\nb", "x" * 201, "unterminated 'quote"])
def test_a_pattern_that_is_not_one_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        validate_pattern(bad)


def test_the_devices_deny_list_is_checked_patterns_each_once() -> None:
    assert check_exec_deny(["git push *", " git push * ", "curl *"]) == ["git push *", "curl *"]
    with pytest.raises(ValueError):
        check_exec_deny(["ok *", 3])
