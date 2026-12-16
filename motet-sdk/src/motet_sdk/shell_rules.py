"""
Motet SDK - Shell command rules: split a command line and decide allow, ask, approve or deny

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    The one matcher for the rules on ``core.device_shell``. The platform
    (an organization's command patterns and a person's rules for a device)
    and the device (its own deny list) both decide with it, so they agree.
    It is pure policy: no I/O, no state.

    ``split_command`` parses a command line with tree-sitter-bash and returns
    every simple command in it, wherever it sits: in a list (``&&``,
    ``||``, ``;``, ``&``, newline), a pipeline, a subshell, a loop or a
    substitution. Each subcommand is its words, with leading variable
    assignments and the wrappers that run the rest of their arguments as the
    command (``WRAPPERS``: ``time``, ``nice``, ``timeout``, ``nohup``,
    ``env``, ``command``, ``exec``, ``sudo``, ``xcrun``, ...) stripped with
    their options. Some things force a prompt whatever the rules say
    (``Split.forced``): a substitution (``$(...)``, backticks, ``<(...)``),
    ``eval``, a shell run with ``-c`` anywhere in its options (``sh -c``,
    ``bash -o pipefail -c``, ...), a program that runs a command built from
    its input or arguments (``RUNS_ARGUMENTS``: ``xargs``, ``watch``, the
    terminal multiplexers ``tmux``, ``screen`` and ``dtach``, ``script``,
    ``ssh``, ``flock``, ``at``, ...; and ``find -exec``, ``env -S``), a
    function definition, a command whose name is not plain text, and
    anything the parser cannot read.

    ``evaluate`` holds every subcommand to the rules: each must pass on its
    own, the strictest result wins, and among rules ``deny`` beats
    ``approve`` beats ``ask`` beats ``allow``. A subcommand no rule matches
    gets ``default`` (``allow`` for a sandboxed command). A forced prompt
    raises the result to at least ``ask``; a ``deny`` still wins.

    A pattern is words, compared word by word (``fnmatch`` within a word,
    so ``*.py`` works); a last word ``*`` matches any further words, none
    included: ``git push *`` matches ``git push`` and ``git push origin
    main``, ``git status`` only ``git status``, and ``*`` every command. A
    first word without ``/`` is compared with the command's base name, so
    ``rm *`` also matches ``/bin/rm -rf x``.

Dependencies:
    - tree-sitter, tree-sitter-bash: the parser (``pip install "motet-sdk[shell]"``)
    - shlex, fnmatch (stdlib): pattern words and their match

Usage:
    from motet_sdk.shell_rules import CommandRule, Effect, evaluate

    rules = [CommandRule("git push *", Effect.ASK, source="person"), CommandRule("rm -rf *", Effect.DENY)]
    verdict = evaluate("git status && git push origin main", rules)
    verdict.effect            # Effect.ASK
    verdict.asked()           # ('git push origin main',)

Notes:
    - The rules are a convenience that saves prompts; the device's sandbox
      is the boundary. ``bash -c`` around a command hides it from a rule,
      which is why it forces a prompt; so does ``tmux new-session -d
      'git push'`` or ``tmux send-keys``, which is why every program in
      ``RUNS_ARGUMENTS`` does too.
    - ``suggested_pattern`` is what "always allow" saves for a subcommand:
      its program and, when the second word is a subcommand name, that word,
      then ``*``.
"""

from __future__ import annotations

import fnmatch
import functools
import posixpath
import re
import shlex
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PATTERN_MAX_CHARS = 200

#: Programs that run the rest of their arguments as the command, and their options that take a value.
WRAPPERS: Dict[str, frozenset] = {
    "time": frozenset({"-f", "-o", "--format", "--output"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
    "nohup": frozenset(),
    "env": frozenset({"-u", "-C", "--unset", "--chdir"}),
    "command": frozenset(),
    "exec": frozenset({"-a"}),
    "sudo": frozenset({"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U", "--user", "--group", "--host",
                       "--prompt", "--chdir", "--chroot"}),
    "doas": frozenset({"-u", "-C"}),
    "setsid": frozenset(),
    "stdbuf": frozenset({"-i", "-o", "-e"}),
    "ionice": frozenset({"-c", "-n", "-p", "-P", "-u"}),
    "xcrun": frozenset({"-sdk", "--sdk", "-toolchain", "--toolchain"}),
}
#: Programs that run a command built from their input or arguments (``find`` only with ``-exec``/``-ok``,
#: ``arch`` only with arguments). Their command is text the split cannot see, as with ``bash -c``: the
#: terminal multiplexers also keep it running after the call, where a later call can type into it.
RUNS_ARGUMENTS = frozenset({
    "xargs", "parallel", "watch",
    "tmux", "screen", "dtach", "abduco", "script",
    "flock", "ssh", "su", "sg", "runuser", "chroot", "unshare", "nsenter", "taskset", "chrt", "prlimit",
    "systemd-run", "at", "batch", "sandbox-exec", "caffeinate", "arch",
})
FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
#: Shells: one run with ``-c`` runs a command line the rules cannot see.
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "csh", "tcsh"})

FORCED_SUBSTITUTION = "it substitutes a command's output ($(...), backticks or <(...))"
FORCED_EVAL = "it runs text as a command (eval)"
FORCED_SHELL_C = "it runs a command line through another shell ({shell} -c)"
FORCED_RUNS_ARGUMENTS = "it runs a command built from its input or arguments ({program})"
FORCED_FUNCTION = "it defines a shell function"
FORCED_NAME = "its program name is not plain text"
FORCED_UNREADABLE = "the command line could not be read"

_SUBCOMMAND_WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


class Effect(str, Enum):
    """What a rule does to the commands it matches, from least to most strict."""

    ALLOW = "allow"
    ASK = "ask"          # the person whose device it is decides
    APPROVE = "approve"  # the person, then the organization's approvers
    DENY = "deny"


_STRICTNESS = {Effect.ALLOW: 0, Effect.ASK: 1, Effect.APPROVE: 2, Effect.DENY: 3}


def stricter(a: Effect, b: Effect) -> Effect:
    """The stricter of two effects."""
    return a if _STRICTNESS[a] >= _STRICTNESS[b] else b


@dataclass(frozen=True)
class CommandRule:
    """One rule: a command pattern and its effect; ``source`` and ``rule_id`` name it in a verdict."""

    pattern: str
    effect: Effect
    source: str = ""
    rule_id: str = ""

    def matches(self, words: Sequence[str]) -> bool:
        return pattern_matches(self.pattern, words)


@dataclass(frozen=True)
class Subcommand:
    """One simple command of a command line: its words (wrappers and assignments stripped) and its text."""

    words: Tuple[str, ...]
    text: str


@dataclass(frozen=True)
class Split:
    """A command line's subcommands, and why it must be asked about whatever the rules say (empty: no reason)."""

    subcommands: Tuple[Subcommand, ...]
    forced: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Part:
    """One subcommand's result: its effect and the rule that decided it (None: the default)."""

    subcommand: Subcommand
    effect: Effect
    rule: Optional[CommandRule] = None


@dataclass(frozen=True)
class Verdict:
    """What the rules make of a command line."""

    effect: Effect
    parts: Tuple[Part, ...] = ()
    forced: Tuple[str, ...] = ()
    reasons: Tuple[str, ...] = field(default=())

    def denied_by(self) -> Optional[Part]:
        """The first subcommand a rule denies, if any."""
        return next((p for p in self.parts if p.effect is Effect.DENY), None)

    def asked(self) -> Tuple[str, ...]:
        """The subcommands that ask (or need approval), as text."""
        return tuple(p.subcommand.text for p in self.parts if p.effect in (Effect.ASK, Effect.APPROVE))

    def suggested_patterns(self) -> Tuple[str, ...]:
        """What "always allow" would save: a pattern for each subcommand that asks only by default.

        Empty when a rule or a forced prompt asks: then allowing a pattern would not stop the prompt.
        """
        if self.forced or self.effect not in (Effect.ASK, Effect.APPROVE):
            return ()
        if any(p.rule is not None and p.effect is not Effect.ALLOW for p in self.parts):
            return ()
        patterns: List[str] = []
        for part in self.parts:
            if part.rule is None and part.effect is not Effect.ALLOW:
                pattern = suggested_pattern(part.subcommand.words)
                if pattern and pattern not in patterns:
                    patterns.append(pattern)
        return tuple(patterns)


class ShellRulesUnavailable(RuntimeError):
    """tree-sitter or its bash grammar is not installed."""


# --- patterns ---


@functools.lru_cache(maxsize=4096)
def _split_pattern(pattern: str) -> Tuple[str, ...]:
    return tuple(shlex.split(pattern))


def pattern_words(pattern: str) -> List[str]:
    """A pattern's words (shell quoting allowed; split once per pattern). ValueError when it cannot be split."""
    return list(_split_pattern(pattern))


def validate_pattern(pattern: str) -> str:
    """The pattern, stripped; ValueError when it is empty, too long, on several lines or not shell words."""
    value = (pattern or "").strip()
    if not value:
        raise ValueError("a command pattern names at least a program, or * for every command")
    if "\n" in value or "\r" in value:
        raise ValueError("a command pattern is one line")
    if len(value) > PATTERN_MAX_CHARS:
        raise ValueError(f"a command pattern is at most {PATTERN_MAX_CHARS} characters")
    try:
        words = pattern_words(value)
    except ValueError as exc:
        raise ValueError(f"{value!r} is not a command pattern: {exc}") from exc
    if not words:
        raise ValueError("a command pattern names at least a program, or * for every command")
    return value


def _word_matches(word: str, pattern_word: str) -> bool:
    return fnmatch.fnmatchcase(word, pattern_word)


def pattern_matches(pattern: str, words: Sequence[str]) -> bool:
    """Whether a subcommand's words match ``pattern`` (see the module notes)."""
    try:
        wanted = pattern_words(pattern)
    except ValueError:
        return False
    if not wanted or not words:
        return False
    if wanted == ["*"]:
        return True
    rest_any = wanted[-1] == "*"
    if rest_any:
        wanted = wanted[:-1]
        if len(words) < len(wanted):
            return False
    elif len(words) != len(wanted):
        return False
    name = words[0]
    first = wanted[0]
    if "/" not in first and "/" in name:
        name = posixpath.basename(name)
    if not _word_matches(name, first):
        return False
    return all(_word_matches(w, p) for w, p in zip(words[1:], wanted[1:]))


def suggested_pattern(words: Sequence[str]) -> str:
    """The pattern "always allow" saves for ``words``: the program, a subcommand word when there is one, then ``*``."""
    if not words:
        return ""
    head = [posixpath.basename(words[0]) if "/" in words[0] else words[0]]
    if len(words) > 1 and _SUBCOMMAND_WORD.match(words[1]):
        head.append(words[1])
    return " ".join([*(shlex.quote(w) for w in head), "*"])


# --- the parser ---


@functools.lru_cache(maxsize=1)
def _language() -> Any:
    try:
        import tree_sitter
        import tree_sitter_bash
    except ImportError as exc:
        raise ShellRulesUnavailable(
            'reading a command line needs tree-sitter and tree-sitter-bash: pip install "motet-sdk[shell]"') from exc
    return tree_sitter.Language(tree_sitter_bash.language())


def _parser() -> Any:
    import tree_sitter

    return tree_sitter.Parser(_language())


def _text(node: Any, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _word(node: Any, source: bytes) -> str:
    """A word as the command receives it, near enough to match: quotes removed, expansions kept as written."""
    kind = node.type
    if kind == "raw_string":
        return _text(node, source)[1:-1]
    if kind == "string":
        return "".join(_word(child, source) if child.type != '"' else "" for child in node.children)
    if kind == "concatenation":
        return "".join(_word(child, source) for child in node.children)
    if kind == "word":
        return re.sub(r"\\(.)", r"\1", _text(node, source))
    return _text(node, source)


def _strip_wrappers(words: List[str], note: Any) -> List[str]:
    """Words without the leading wrappers, their options and (``env``) assignments: ``nice -n 5``, ``timeout 30``,
    ``env FOO=1``, ``sudo -u x``. ``env -S``, which splits a string into a command line, forces a prompt."""
    while words and posixpath.basename(words[0]) in WRAPPERS:
        name = posixpath.basename(words[0])
        rest = words[1:]
        while rest and (rest[0].startswith("-") or (name == "env" and "=" in rest[0])):
            option = rest.pop(0)
            if option == "--":
                break
            if name == "env" and (option in ("-S", "--split-string") or option.startswith(("-S", "--split-string="))):
                note(FORCED_RUNS_ARGUMENTS.format(program="env -S"))
            if option in WRAPPERS[name] and rest:
                rest.pop(0)
        if name == "timeout" and rest:
            rest.pop(0)  # the duration
        words = rest
    return words


def _runs_arguments(words: Sequence[str]) -> Optional[str]:
    """The program's name when ``words`` runs a command built from its input or arguments, else None."""
    name = posixpath.basename(words[0]) if words else ""
    if name == "arch" and len(words) == 1:
        return None  # prints the machine's architecture
    if name in RUNS_ARGUMENTS:
        return name
    if name == "find" and any(arg in FIND_EXEC for arg in words[1:]):
        return "find -exec"
    return None


def _shell_with_c(words: Sequence[str]) -> Optional[str]:
    """The shell's name when ``words`` runs a shell with ``-c`` in any of its short options, else None.

    Any argument counts, not only those before the script, so an option that
    takes a value (``-o pipefail``) cannot hide ``-c``; a script given ``-c``
    as its own argument asks too, which is safe.
    """
    if not words:
        return None
    name = posixpath.basename(words[0])
    if name not in SHELLS:
        return None
    for arg in words[1:]:
        if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
            return name
    return None


def split_command(command: str) -> Split:
    """Every simple command in ``command``, and the reasons it must be asked about (see the module notes).

    Raises ShellRulesUnavailable when the parser is not installed.
    """
    source = command.encode("utf-8")
    tree = _parser().parse(source)
    forced: List[str] = []
    found: List[Subcommand] = []

    def note(reason: str) -> None:
        if reason not in forced:
            forced.append(reason)

    stack = [tree.root_node]  # depth first, children in order: subcommands come out in the line's order
    while stack:
        node = stack.pop()
        kind = node.type
        if kind == "ERROR" or node.is_missing:
            note(FORCED_UNREADABLE)
        elif kind in ("command_substitution", "process_substitution"):
            note(FORCED_SUBSTITUTION)
        elif kind == "function_definition":
            note(FORCED_FUNCTION)
        elif kind == "command":
            sub = _subcommand(node, source, note)
            if sub is not None:
                found.append(sub)
        stack.extend(reversed(node.children))
    if tree.root_node.has_error:
        note(FORCED_UNREADABLE)
    return Split(subcommands=tuple(found), forced=tuple(forced))


def _subcommand(node: Any, source: bytes, note: Any) -> Optional[Subcommand]:
    name = node.child_by_field_name("name")
    if name is None:
        return None  # assignments alone (``a=1``): their values are walked for substitutions
    plain = all(child.type in ("word", "string", "raw_string", "concatenation", "number") for child in name.children) \
        and not any(d.type in ("simple_expansion", "expansion", "command_substitution") for d in _descendants(name))
    if not plain:
        note(FORCED_NAME)
    words = [_word(name.children[0] if name.children else name, source)]
    words.extend(_word(arg, source) for arg in node.children_by_field_name("argument"))
    words = _strip_wrappers(words, note)
    if not words:
        return None
    if posixpath.basename(words[0]) == "eval":
        note(FORCED_EVAL)
    shell = _shell_with_c(words)
    if shell:
        note(FORCED_SHELL_C.format(shell=shell))
    runner = _runs_arguments(words)
    if runner:
        note(FORCED_RUNS_ARGUMENTS.format(program=runner))
    return Subcommand(words=tuple(words), text=" ".join(words))


def _descendants(node: Any) -> Iterable[Any]:
    stack = list(node.children)
    while stack:
        current = stack.pop()
        yield current
        stack.extend(current.children)


# --- the verdict ---


def evaluate(command: str, rules: Iterable[CommandRule], *, default: Effect = Effect.ALLOW) -> Verdict:
    """Hold every subcommand of ``command`` to ``rules`` (see the module notes); the verdict.

    A command line with no subcommand at all (only assignments or
    comments) is ``default``, raised by any forced prompt.
    """
    kept = list(rules)
    split = split_command(command)
    parts: List[Part] = []
    effect = Effect.ALLOW if split.subcommands else default
    for sub in split.subcommands:
        matched = [r for r in kept if r.matches(sub.words)]
        rule = max(matched, key=lambda r: _STRICTNESS[r.effect]) if matched else None
        part_effect = rule.effect if rule is not None else default
        parts.append(Part(subcommand=sub, effect=part_effect, rule=rule))
        effect = stricter(effect, part_effect)
    if split.forced and effect is not Effect.DENY:
        effect = stricter(effect, Effect.ASK)
    reasons: List[str] = []
    for part in parts:
        if part.rule is not None and part.effect is not Effect.ALLOW:
            where = f" ({part.rule.source})" if part.rule.source else ""
            reasons.append(f"{part.subcommand.text!r} matches {part.effect.value} rule {part.rule.pattern!r}{where}")
    reasons.extend(split.forced)
    return Verdict(effect=effect, parts=tuple(parts), forced=split.forced, reasons=tuple(reasons))


__all__ = [
    "CommandRule", "Effect", "FORCED_EVAL", "FORCED_FUNCTION", "FORCED_NAME", "FORCED_RUNS_ARGUMENTS", "FORCED_SHELL_C",
    "FORCED_SUBSTITUTION", "FORCED_UNREADABLE", "PATTERN_MAX_CHARS", "Part", "SHELLS", "ShellRulesUnavailable",
    "RUNS_ARGUMENTS", "Split", "Subcommand", "Verdict", "WRAPPERS", "evaluate", "pattern_matches", "split_command", "stricter",
    "suggested_pattern", "validate_pattern",
]
