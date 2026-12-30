#!/usr/bin/env python3
"""PreToolUse guard for the Bash verbs on the allow list. Closes #60.

`.claude/settings.json` allows `pytest`, `git status`, `git diff` and `git log`
without prompting. A permission rule is a prefix match that stops at the verb,
so everything after it is unconstrained -- and three of those verbs reach a
long way past "read-only":

* `pytest <path>` imports whatever the path names, wherever it is, and runs its
  module-level code. Code inside a Python process is not a tool call, so no
  ask or deny rule ever sees what it does. `-p`, `-c`, `--rootdir` and friends
  load code or relocate collection the same way.
* `git diff --no-index <a> <b>` prints any two files on the machine, past the
  `Read(./.env)` deny entry (a Read-tool rule, not consulted for Bash).
* `--output=<path>` on `git diff` or `git log`, and a shell redirection on any
  of the verbs, create or truncate any file the process can write.

No rule can say "bare `pytest`, but not `pytest` with a path", so this hook
does. It is given the whole command string and it denies the spellings above.
Everything else is left alone: the hook prints nothing and exits 0, which
hands the call back to the normal permission flow -- it never *grants*
anything. In particular, the usual invocations still run without a prompt:
`pytest -q`, `pytest tests/test_parsers.py::test_name -k expr`, the coverage
line CI uses, `git diff --stat HEAD~1 HEAD`, `git log --oneline -20`.

How it reads a command: it is tokenised the way a shell would (quotes respected;
`;`, `&&`, `||`, `|`, `&`, `(`, `)` and newlines split it into simple
commands), and each simple command whose verb is guarded is checked on its own.
Anything the guard cannot see through -- `$var`, `$(...)`, a backtick, a brace
expansion, a glob standing where an option goes, a string that does not
tokenise -- is denied rather than guessed at, but only in a guarded command;
`echo $HOME` is not this hook's business. The exception is a command
substitution, which is checked against the whole string rather than one
command, because it is the construct that moves words between them: see
`_SUBSTITUTION_RE`.

The guard only holds while the string it reads is the string the shell runs.
Seven ways that used to come apart, all of them a bypass:

* `#` starts a comment in `shlex` wherever it appears, but in a shell only at
  the start of a word. `pytest --ignore=z#z /tmp/evil.py` reached the guard as
  `pytest --ignore=z` -- clean -- and reached pytest whole. The lexer is given
  no comment character now, so nothing is dropped; a real trailing comment is
  read as arguments and refused, which is the safe direction to be wrong in.
  That reading alone pairs the apostrophes of two comments and hides the lines
  between them inside one word, so a string it passes is read again with each
  comment and here-document body taken out (`_without_comments`, #487), and
  each body is read by itself and after the lines up to its `<<`, since a
  shell may run it as a script.
* Brace expansion happens after the guard has looked and spells a denied flag
  out of tokens that do not contain it: `git diff --no-inde{x,x} a b` is
  `git diff --no-index --no-index a b` by the time git sees it. Braces are
  refused rather than expanded here, because an expander that disagreed with
  the shell in the other direction would be this same bug again.
* A `VAR=value` assignment in front of the verb was popped off before any of
  the above ran, so neither half of it was read: not the value, which is shell
  text like any other word (`FOO=$(...) pytest -q` substituted unseen), and not
  the name, unless the verb happened to be pytest -- so
  `GIT_EXTERNAL_DIFF=prog git diff HEAD~1 HEAD` ran `prog` once per changed
  path. The shell applies an assignment to the process the allow list started,
  which makes it part of the command; it is read with the rest of the command
  now, against a safe list of names rather than a list of dangerous ones (#115).
  Three spellings of the same assignment go with it: bash's `NAME+=value`
  append form, which creates the variable when it is unset; the export family
  (`export NAME=value`, `declare -x`, `typeset -x`, `readonly`), which bash
  applies to every command it runs later in the same string; and a wrapper
  (`env`, `command`, `timeout`, and `env -S` above all), whose own options this
  guard does not model and which is therefore denied in front of a guarded
  verb rather than guessed at. Two more went in with the whole-corpus pass
  (#120): a bare `export NAME` that a later command assigns to, and `set -a`,
  which exports every assignment after it without naming a builtin at all.
* zsh's `noglob` is a wrapper Claude Code's permission matcher steps over, and
  the guard did not know it, so `noglob pytest -p evil` reached
  `Bash(pytest *)` unchecked. A bare `noglob` takes no options, so the command
  after it is checked in its place; a path spelling (`/usr/bin/noglob`) is some
  other program and is denied like the wrappers above.
* An operand naming a path outside the checkout is `--no-index` with no option
  written. Given two paths and at least one outside the working tree,
  `git diff` prints both files whole -- verified against git 2.55.0, where
  `git diff .env /etc/hostname` printed the .env that `Read(./.env)` exists to
  withhold. The string begins `git diff `, so `Bash(git diff *)` approves it
  and there is no option on the line for the denied-option list to match. A
  leading `~` counts as outside whatever `HOME` is set to, because bash
  expands it before git runs.
* A redirection may stand in front of the command name -- bash reads
  `>out git diff HEAD` and `git diff HEAD >out` as the same command. The
  operator used to be read as the command's name, so the guard fell through
  its dispatch and charged the write to nothing.
* A wrapper spelled with a `\\` is read differently by the matcher and the
  shell. Claude Code's permission matcher cuts the command word at its last
  `/` or `\\` and steps over the wrapper it finds there, reading the command
  as typed; bash takes an unquoted `\\` out before the word reaches it, so
  `/usr/bin\\timeout 5 pytest -q >out` reaches the matcher ending in
  `timeout` -- stepped over, matching `Bash(pytest *)` -- while bash looks
  for the file `/usr/bintimeout`, neither a wrapper nor a guarded verb, after
  truncating `out`. The guard now also scans the command word as typed for
  this spelling (`_backslash_wrapper`, #128).

Three shapes of the corpus are decided as *not reachable* rather than refused,
so a later pass does not work them out again. Each rests on the allow list,
not on a guess about what is dangerous:

* A git global option before the subcommand -- `git -c diff.external=prog
  diff`, `--exec-path`, `--config-env`. These do reach git, and `-c
  diff.external=` is the config spelling of `GIT_EXTERNAL_DIFF`. What stops
  them in the default mode is that `Bash(git diff *)` matches a string
  beginning `git diff `, and a global option puts `git -c` at the front
  instead. Bypass and auto modes prompt for nothing, though, and a gate
  refuses the protected action however it is reached
  (Danathar/atomic-image-builder#772). So the global options that undo the
  `safe.bareRepository=explicit` setting in `.claude/settings.json` are
  refused on every git command (`_check_git_globals`, #462): `--git-dir`,
  `--work-tree`, `--bare` and a `GIT_DIR=` or `GIT_WORK_TREE=` in front name
  the repository, which `explicit` allows by design, so a bare repository a
  branch planted loads its `diff.*.textconv` program again; and `-c safe.*`
  or `--config-env safe.*` sets the key at command scope, which wins over
  the settings env. `-C` with a directory outside the checkout is refused
  too, since its operands then name files there, and the subcommand behind
  any global option is checked as if it stood first (#470). `-c` and
  `--config-env` are refused for every key outside a short list of sections
  that name no program (`_GIT_SAFE_CONFIG_SECTIONS`), since `diff.external`,
  `core.fsmonitor` and many other keys name a program git runs (#556). The
  other global options stay unreachable in this sense.
* A brace-expanded command name, `{,git} diff`. bash drops the empty
  alternative as an unquoted null word, so this really does run git (checked
  against bash 5.3); the string begins `{,git}` and matches no row.
* `python -m pytest`, which the guard checks anyway. No row covers it --
  `Bash(pytest *)` wants a string beginning `pytest ` -- so it prompts on its
  own account; it is read here because a guard that recognised one spelling of
  an interpreter and not another would be deciding by accident.

A redirection written after a subshell, a brace group or another compound
command, `(git diff HEAD) >README.md` or `{ git log --stdin; } <.env`, used to
be the fourth such shape (#144): Claude Code asks before it runs any command
that contains one. Bypass and auto modes ask for nothing, so it is refused now
when a guarded command comes before it, and so is a redirection on the call of
a function defined in the string, with `eval` and `trap` texts read in place,
and one on an `exec` that runs no command and so redirects the shell itself
(#556). See `_check_redirected_groups`.

A command need not be an argument either. A shell with no script runs what it
reads on standard input, so `echo 'git diff --no-index a b' | bash`, the same
through `printf`, and `bash <<< '...'` run git while the string holds only text
(#565). Such text is checked as `bash -c` would run it. See
`_check_fed_shells`; here-document bodies are read by `_decide_uncommented`.
Text the string does not hold (a file, another program's output) cannot be read
here.

A command can also run later than it is written (#572): a function's body when it is
called, a `trap` text at the end, a loop's body again on each pass. A change
written after it reaches it then, so `f() { git diff HEAD; }; export
GIT_EXTERNAL_DIFF=prog; f` runs prog. Each is checked a second time where the
changes have been made. See `_run_later` and `_loops_twice`. A `NAME=value` in
front of a special builtin such as `exit` or `:` is such a change too (#578).

Nothing here reasons across Bash tool calls. A call does not inherit the
previous call's environment (verified on Claude Code 2.1.267: `export X=1` in
one call, `echo ${X:-UNSET}` in the next, prints UNSET), so the export rule is
about one command string -- which is where bash really does apply an export to
every later command. Where a spelling prompts rather than being refused here,
the reason is Claude Code's own matcher: an allow rule has to match each
subcommand of a string independently, across `;`, `&&`, `||`, `|`, `|&`, `&`
and a newline.

Exercised by `tests/test_agent_permissions.py`. If you change what is denied
here, change the tables there.
"""

from __future__ import annotations

import fnmatch
import itertools
import json
import os
import re
import shlex
import sys
import time
from collections import deque
from collections.abc import Iterator
from pathlib import Path

# The project root is two levels up from this file; `CLAUDE_PROJECT_DIR` is the
# same directory when Claude Code runs the hook, but the file location is what
# the tests rely on, so it is the primary source.
_PROJECT_DIR = Path(__file__).resolve().parents[2]
_TESTS_DIR = _PROJECT_DIR / "tests"

_GIT_VERBS = {"status", "diff", "log"}

# What this hook covers, spelled the way the allow list spells its Bash verbs.
# `tests/test_agent_permissions.py` asserts every `Bash(...)` allow entry is in
# this set, so a new verb cannot join the allow list without a decision here.
GUARDED = {"pytest", *(f"git {verb}" for verb in _GIT_VERBS)}

# Interpreter spellings for `python -m pytest`.
_PYTHON_RE = re.compile(r"^python(3(\.\d+)?)?$")

# The names pytest itself runs under. Every pytest wheel installs a `py.test`
# console script beside `pytest`, with the same entry point, and distributions
# add `pytest-3`, `py.test-3` and `pytest-3.N`. The guard used to read only
# `pytest`, so `py.test -p evil` was never checked at all: no allow row matches
# it, but bypass and auto modes prompt for nothing.
_PYTEST_NAME_RE = re.compile(r"^py\.?test(-3(\.\d+)?)?$")

# An assignment as bash's grammar spells it, which is wider than `NAME=value`.
# `NAME+=value` appends and *creates* the variable when it is unset, so
# `GIT_EXTERNAL_DIFF+=prog git diff HEAD~1 HEAD` is the same environment as the
# plain form; the `^[A-Za-z_][A-Za-z0-9_]*=` this replaces did not match it, so
# the word went on to be read as the command's name and the guard returned
# without checking anything. Group 1 is the variable, without the `+`.
_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\[[^\]]*\])?\+?=")

# `export NAME=value`, and the three builtins that spell the same thing with a
# flag. What they set is in the environment of every command bash runs later in
# the same string, so the assignment reaches a guarded verb that carries none
# of its own: `export GIT_EXTERNAL_DIFF=prog; git diff HEAD~1 HEAD` ran prog
# once per changed path while the git command looked bare. The builtin is
# refused rather than its options read, because the flag that exports has
# several spellings (-x, -gx, a plain `NAME=value` after an earlier
# `declare -x NAME`) and a half-read option list is a guard that disagrees with
# bash in some other direction.
_EXPORT_BUILTINS = frozenset({"export", "declare", "typeset", "readonly"})

# The special builtins. A `NAME=value` in front of one can outlive it: a `trap`
# text that runs as `exit` ends the shell or `eval` fails sees it, and in POSIX
# mode it stays set for every later command. bash counts `source` with `.`.
# See `_sets_for_a_call`.
_SPECIAL_BUILTINS = frozenset(
    {":", ".", "source", "break", "continue", "eval", "exec", "exit", "export"}
    | {"readonly", "return", "set", "shift", "times", "trap", "unset"}
)

# Words that stand in front of a command's name without being the command:
# the reserved words that open or continue a compound command, and the
# `command` and `builtin` prefixes. The export and assignment rules read the
# first word of a simple command, so `then HOME=planted`, `do export X=1` and
# `command export HOME=planted` hid the assignment from them, and the git
# command after it read the `.gitconfig` a branch committed (#470).
_LEADING_KEYWORDS = frozenset(
    {"if", "then", "else", "elif", "while", "until", "do", "{", "!", "command", "builtin"}
)

# The builtins that move the shell to another directory for every later
# command. Every operand check here resolves a path against the working
# directory, so `cd /tmp && git diff -- x .env` passed as two in-tree operands,
# then git ran outside any repository, fell back to `--no-index` by itself and
# printed /tmp/.env (git 2.47, #472). It is the shell's spelling of
# `git -C /tmp`, which `_check_git_globals` refuses. See `_directory_change`.
_DIRECTORY_CHANGERS = frozenset({"cd", "pushd", "popd"})

# A change that stays inside adds a directory every later command is checked
# from; past this many the string counts as having left the checkout.
_MAX_DIRECTORIES = 8

# Builtins that assign the variable they are given, without an `=` in sight:
# `while read -r HOME; do git log -1; done < f` changes the exported `HOME`
# for the git command in the loop (#470). The value is the short options
# that take a value, so the walk does not read that value as a name; for
# `read`, `-a NAME` names the variable too.
_ASSIGNING_BUILTINS = {
    "read": "adinNptu",
    "mapfile": "dnOsuCc",
    "readarray": "dnOsuCc",
    "wait": "p",
}

# The option whose value is a name the builtin assigns, where it is not `-a`:
# `wait -p NAME` stores the id of the job that ended in NAME, so
# `wait -p PATH; git log -1` empties the search path git runs programs from.
_NAMING_OPTION = {"wait": "p"}

# Loop headers and builtins that assign the operand at this position:
# `for NAME in ...`, `select NAME in ...`, `getopts optstring NAME`.
_NAMED_OPERAND = {"for": 0, "select": 0, "getopts": 1}

# Names a guarded command loads from when they are in its environment. The
# builtins above assign ordinary loop variables far more often than these
# (`read -r line`, `let i=1`), so for them the guard asks whether the name
# is one of these rather than whether it is on `SAFE_ENV`: git reads its
# config from `HOME` and `XDG_CONFIG_HOME` and its programs from `PATH`, and
# `GIT_*` names reach it directly. A plain `NAME=value` is still read against
# `SAFE_ENV`.
_LOADED_NAMES = frozenset(
    {"HOME", "PATH", "XDG_CONFIG_HOME", "PAGER", "EDITOR", "VISUAL", "BASH_ENV", "ENV"}
)
_LOADED_PREFIXES = ("GIT_", "LD_", "PYTHON", "PYTEST_", "LESS")

# An arithmetic assignment operator standing as a word of its own, as in
# `(( HOME = 1 ))`, where the name is a word before it.
_ARITHMETIC_ASSIGN_RE = re.compile(r"^(?:[-+*/%&|^]|<<|>>)?=(?!=)")

# The `[[ ]]` comparisons that read both sides as arithmetic expressions, so
# `[[ x=HOME=1 -eq 1 ]]` assigns HOME as `(( x=HOME=1 ))` does.
_NUMBER_TESTS = frozenset({"-eq", "-ne", "-lt", "-le", "-gt", "-ge"})

# A `{NAME}` or `{NAME[subscript]}` word right before a redirection: bash opens
# a new file descriptor and stores its number in NAME, so
# `exec {HOME}>/dev/null` sets HOME, and a subscript is read as arithmetic.
_DESCRIPTOR_VARIABLE_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*(\[.*\])?\}")

# A `$NAME` or `${...}` expansion inside an arithmetic expression, which reads
# the name without assigning it: `[[ ${#PATH} -gt 0 ]]` changes nothing. The
# body of a `${...}` is kept apart from its leading name, because a substring
# offset or a subscript in it is itself arithmetic: `${x:HOME=1}` and
# `${a[HOME=1]}` assign HOME.
#
# A positional parameter is one digit (`$1HOME` is `$1` then the text `HOME`),
# and inside arithmetic a default body is kept, since bash expands it and then
# evaluates it (`(( ${y-HOME=1} ))`).
_EXPANSION_RE = re.compile(
    r"\$(?:\{#?([A-Za-z_][A-Za-z0-9_]*)?([^}]*)\}|[0-9]|[A-Za-z_][A-Za-z0-9_]*)"
)

# The start of a `${name:offset` or `${name[subscript` expansion, whose rest
# is read as arithmetic.
_ARITHMETIC_EXPANSION_START_RE = re.compile(
    r"\$\{[#!]?(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+)?(?=\[|:(?![-=+?]))"
)

# `$_`, `$1`, `${1}`, `${_}`, `$@` and `$*`: values the guard cannot see.
# In the braced form any character that cannot continue a name ends the
# special parameter, so every operator after it counts: `${1?}`, `${_?}` and
# `${@?}` expand the value too (#542). `${_x}` is the name `_x`, not `$_`.
_SPECIAL_EXPANSION_RE = re.compile(
    r"\$(?:[0-9@*]|_(?![A-Za-z0-9_])|\{[#!]?(?:[0-9]+|_|[@*])(?![A-Za-z0-9_]))"
)
_UNKNOWN_EXPANSION = "a special parameter (`$_`, `$1`, `$@`)"

# A name held in a variable, which the guard cannot see either:
# `for n in HOME; do local $n=/tmp; git log -1; done` set HOME for git, as
# `read $n`, `printf -v $n`, `(( $n = 1 ))`, `let $n=1` and `unset $n` do
# (#543). In arithmetic it is a `$` expansion right before an assignment
# operator or next to `++`/`--`, a literal tail included (`${n}ME = 1`), so
# a comparison such as `(( $n == 1 ))` or `(( $n <= 1 ))` stays a read.
_VARIABLE_NAME = "a name held in a variable (`local $n=x`, `read $n`)"
# The markers for a name the guard cannot read; each stands for "a loaded name".
_NAME_MARKERS = (_UNKNOWN_EXPANSION, _VARIABLE_NAME)
_ASSIGNED_EXPANSION_RE = re.compile(
    r"\$(?:\{[^}]*\}|[A-Za-z_][A-Za-z0-9_]*)[A-Za-z0-9_]*(?:\[[^\]]*\])?\s*"
    r"(?:(?:[-+*/%&|^]|<<|>>)?=(?!=)|\+\+|--)"
    r"|(?:\+\+|--)\s*[A-Za-z0-9_]*\$[{A-Za-z_]"
)

# `${!n:=x}` and `${!n=x}` assign the variable whose name `n` holds, as
# `${n:=x}` assigns `n`: with n=HOME it points HOME at x for git.
_INDIRECT_DEFAULT_RE = re.compile(r"\$\{![^}]*?:?=")


def _holds_variable(word: str) -> bool:
    """Whether the name part of a name operand (before `[` or `=`) holds a `$`.

    `read HO$n`, `local ${n}ME=/tmp` and `wait -p $n` assign a name the guard
    cannot read, so each counts as a loaded name (#543).
    """
    return "$" in word.partition("[")[0].partition("=")[0]


def _expansion_arithmetic(match: re.Match) -> str:
    """The text of an expansion that bash reads as arithmetic.

    The body is kept whole, a default included: bash expands `${y-HOME=1}`
    first and then evaluates the result, so `(( ${y-HOME=1} ))` assigns HOME.
    Only `_ARITHMETIC_EXPANSION_START_RE` leaves `${x:-HOME}` alone, because
    outside arithmetic a default word is plain text.
    """
    return match.group(2) or ""


# Words that run another command and whose own options this guard does not
# model. `env GIT_EXTERNAL_DIFF=prog git diff HEAD~1 HEAD` put the assignment
# behind a word the guard read as the verb, so it returned at the first `if`.
# `env -S` goes further and hides the whole invocation inside one word. Like
# every other construct the guard cannot see through, a wrapper standing in
# front of a guarded verb is denied rather than guessed at.
#
# The list covers every wrapper Claude Code's permission matcher steps over
# before it compares a command with an allow row (timeout, time, nice, stdbuf,
# nohup, command, builtin, noglob, and xargs through its `xargs <prefix>`
# case), because each of those reaches `Bash(pytest *)` or `Bash(git diff *)`
# with no prompt. The matcher compares what follows the word's last `/` or
# `\`, so `/usr/bin/noglob pytest -p evil` and `'./shim\nohup' git diff HEAD`
# are approved as readily as the bare spelling. A `/` spelling is read below
# with its directory taken off; a `\` spelling is refused on the string as
# typed (`_backslash_wrapper`), because bash takes an unquoted `\` out.
# `noglob` was missing: `noglob pytest -p evil` and
# `noglob git diff --no-index /dev/null ./.env` passed this guard, and matched
# the allow rows. A bare `noglob` is zsh's precommand modifier, which takes no
# options and turns off globbing for the command after it, so that command is
# checked in its place (`_check_command` steps over it). Only a path spelling
# reaches this list: `/usr/bin/noglob` or `$HOME/bin/noglob` is some other
# program the matcher reads as the modifier, and the guard cannot see what it
# runs. In bash a bare `noglob` is not a command, but bash has already applied
# any redirection by then, and the step-over checks that too.
_WRAPPERS = frozenset(
    {
        "env",
        "command",
        "exec",
        "time",
        "builtin",
        "nohup",
        "nice",
        "timeout",
        "noglob",
        "stdbuf",
        "xargs",
    }
)

# Programs that run a command of their own choosing which Claude Code's
# permission matcher does not step over: `flock /tmp/l git diff
# --no-index /dev/null .env` matches no allow row, so in the default mode
# Claude Code asks first. That prompt is not the boundary -- bypass and auto
# modes prompt for nothing, and the fleet's rule is that a gate refuses the
# protected action behind any wrapper, prompted or not
# (Danathar/atomic-image-builder#772). The guard read the wrapper as the
# command's name and returned, so the git command behind it was never checked.
#
# Their options are where the reach is, so they are not modelled: `chrt -o +0`
# and `flock -n /tmp/l` take values that look like a command, `unshare --wd`,
# `nsenter --wd`, `bwrap --chdir`, `flatpak-spawn --directory` and `find
# -execdir` move the command out of this checkout, `systemd-run` starts it in
# the home folder or under a `--setenv=HOME=...` of its own,
# `flatpak-spawn --env=GIT_EXTERNAL_DIFF=...` sets what git runs, `find -exec ...
# {}` hands it operands that are not in this string, and `watch` and
# `flock -c` hand it to `sh -c` as one string. A guarded verb anywhere behind
# one of these is refused whatever the wrapper's own arguments are; one that
# runs nothing guarded (`flock /tmp/l make`, `watch -n 2 ls`) is left alone.
_OPAQUE_WRAPPERS = frozenset(
    {
        "flock",
        "watch",
        "taskset",
        "chrt",
        "unshare",
        "ionice",
        "find",
        "systemd-run",
        "bwrap",
        "nsenter",
        "flatpak-spawn",
    }
)

# A guarded word behind an opaque wrapper, as a word of its own or inside a
# command string (`watch 'git diff ...'`). Narrower than `_GUARDED_WORD_RE` in
# one place: a `.` in front does not count, so `find . -path ./.git -prune`,
# which runs nothing, is not read as naming git.
_OPAQUE_GUARDED_RE = re.compile(r"(?<![\w.])(py\.?test|git)\b")

# No list of programs that run a command is complete: `setarch x86_64 git diff
# --no-index /dev/null .env`, `prlimit`, `setpriv`, `sudo` and `strace -o log`
# run the words after them, and `sh -c '...'` and `script -qc '...'` hand a
# shell one string. None of them is in either list above, so the guard read
# each as the command's name and returned (#397). They match no allow row, so
# the default mode prompts, but bypass and auto modes do not. So behind any
# program that is not itself guarded, the guarded command it would run, and
# any command string one of its words carries, is checked as a command of its
# own (`_check_unlisted_program`). A command that passes alone still passes
# behind any program (`sudo git diff HEAD`). These print or match their
# arguments and never run them, so they are not read at all, which keeps
# `grep -rn 'git diff --no-index' docs` working; only the bare spelling counts,
# and leaving a program out of this set can only over-refuse.
_ARGUMENT_ONLY_PROGRAMS = frozenset({"echo", "printf", "grep", "egrep", "fgrep"})

# What separates the words of a command string a program hands to a shell:
# whitespace and the shell's own punctuation. A word without one is a single
# word, not a command string.
_COMMAND_STRING_RE = re.compile(r"[\s();<>|&]")

# Each guarded command behind such a program is checked from where it starts to
# the end of the command, so the work grows with the square of the words: 700
# repeats of `git diff HEAD` behind one program took 18 seconds, and Claude
# Code lets the command run when the hook times out. Past this many the
# command is refused unread; no real invocation runs that many.
_MAX_UNLISTED_INNER = 8

# That cap bounds one way the work grows, not all of them. A short-option
# cluster is read as a command string from every letter on, and each of those
# strings is decided in full, so `true '-aaaa...cgit log y y ...'` costs the
# square of its length: about 54 KB of it outlasted the 10-second hook timeout
# in `.claude/settings.json`, and a `git diff --no-index /dev/null .env` after
# it then ran unchecked. Rather than cap each loop that can grow, the whole
# decision gets a deadline; a command still being read when it passes is
# refused. Half the hook timeout leaves room for the interpreter to start.
_BUDGET_SECONDS = 5.0
_deadline: float | None = None

# Set while a command string handed to a program is decided, when a command
# before that program may have made a directory entry (see `_directory_change`):
# `ln -s / t && sh -c 'cd t && git diff -- x .env'`.
_made_before = False

# Environment assignments in front of the verb. The shell applies them to the
# process the allow list started, so they are part of the command, not a detail
# of it -- and several reach further than anything the option tables refuse:
# `GIT_EXTERNAL_DIFF` names a program git runs once per changed path,
# `PYTHONWARNINGS` imports its category's module at interpreter startup, and
# `LD_PRELOAD` runs an object in the process before Python starts.
#
# This is an allow list for the same reason the pytest options are: a deny list
# of the names thought of so far admits every name nobody thought of, and the
# three above were all outside the one that stood here (#115). A variable has to
# be added on purpose, and only the ones below change nothing about what the
# command loads or runs.
SAFE_ENV = {
    "GOODREADS_LIVE",  # the live suite's switch: GOODREADS_LIVE=1 pytest tests/e2e
    "GOODREADS_USER_ID",  # the shelf tools' default id, for a live run
    "CI",
    "TZ",
    "LANG",
    "LC_ALL",
    "NO_COLOR",
    "FORCE_COLOR",
    "PY_COLORS",
}

# pytest options the guard lets through. The value is whether the option takes
# an argument, which matters for telling `-k expr` apart from a path. Anything
# not listed is denied, so a new option has to be added here on purpose; the
# ones deliberately absent load code (`-p`, `-c`, `--pdbcls`, `--pyargs`,
# `--doctest-modules`), relocate collection (`--rootdir`, `--confcutdir`,
# `--import-mode`, `-o`/`--override-ini`), or write files (`--basetemp`, which
# also deletes, `--junitxml`, `--log-file`, `--debug`). Three listed options are
# safe only for some values, and their values are checked: `--cov-report`
# (terminal reporters only), `-W`/`--pythonwarnings` (no dotted category) and
# `--cov` (no dotted package name).
_PYTEST_SHORT = {
    "q": False,
    "v": False,
    "x": False,
    "s": False,
    "l": False,
    "h": False,
    "k": True,
    "m": True,
    "r": True,
    "W": True,
}
_PYTEST_LONG = {
    "--quiet": False,
    "--verbose": False,
    "--exitfirst": False,
    "--capture": True,
    "--showlocals": False,
    "--no-showlocals": False,
    "--help": False,
    "--version": False,
    "--keyword": True,
    "--markers": False,
    "--fixtures": False,
    "--fixtures-per-test": False,
    "--strict-markers": False,
    "--strict-config": False,
    "--strict": False,
    "--tb": True,
    "--full-trace": False,
    "--color": True,
    "--code-highlight": True,
    "--maxfail": True,
    "--durations": True,
    "--durations-min": True,
    "--lf": False,
    "--last-failed": False,
    "--ff": False,
    "--failed-first": False,
    "--nf": False,
    "--new-first": False,
    "--sw": False,
    "--stepwise": False,
    "--sw-skip": False,
    "--stepwise-skip": False,
    "--lfnf": True,
    "--last-failed-no-failures": True,
    "--cache-clear": False,
    "--cache-show": False,
    "--co": False,
    "--collect-only": False,
    "--continue-on-collection-errors": False,
    "--deselect": True,
    "--ignore": True,
    "--ignore-glob": True,
    "--runxfail": False,
    "--no-header": False,
    "--no-summary": False,
    "--no-fold-skipped": False,
    "--disable-warnings": False,
    "--disable-pytest-warnings": False,
    "--pythonwarnings": True,
    "--setup-only": False,
    "--setup-show": False,
    "--setup-plan": False,
    "--timeout": True,
    # pytest-cov, as CI invokes it. `--cov-report` is checked separately: only
    # the terminal reporters are allowed, because `html:` and `xml:` name a
    # path to write.
    "--cov": True,
    "--cov-report": True,
    "--cov-fail-under": True,
    "--cov-branch": False,
    "--no-cov": False,
    "--no-cov-on-fail": False,
    "--cov-append": False,
    "--cov-reset": False,
}
_COV_REPORT_RE = re.compile(r"^(term|term-missing)(:skip-covered)?$|^$")

# Options whose value is optional: argparse `nargs="?"`, which takes the next
# word only when it does not look like an option. `--cov` is one -- bare, it
# measures the rootdir. Reading it as always taking the next word let that word
# through unchecked while pytest read it as an option of its own:
# `pytest --cov --junitxml=/path` wrote /path, `pytest --cov -pmod` imported
# `mod`, and `pytest --cov --basetemp=/dir` emptied /dir. So the next word is
# its value only when it does not start with `-`; otherwise it is read as the
# option pytest will read it as. `--cache-show` is optional too, but it is
# listed as a flag, so the word after it is checked as a path: the stricter
# reading, and the safe one. `tests/test_agent_permissions.py` replays every
# entry against pytest's own parser.
_PYTEST_OPTIONAL_VALUE = frozenset({"--cov"})


def _check_warning_filter(value: str) -> None:
    """Refuse a `-W` value whose warning category is a dotted name (#117).

    pytest resolves the category of `action:message:category:module:lineno`
    by importing the module of a dotted name before a test is collected:
    `-W ignore::this.W` imports `this` and runs its top-level code, the reach
    `-p` is refused for. A built-in category has no dot, and that is all this
    repository passes (`-W error::DeprecationWarning`).
    """
    parts = value.split(":")
    category = parts[2].strip() if len(parts) > 2 else ""
    if "." in category:
        raise Denied(
            f"`-W {value}` names the warning category `{category}`, and pytest "
            "imports the module of a dotted category before it runs anything; "
            "only a built-in category (no dot) is allowed"
        )


def _check_cov_source(value: str) -> None:
    """Refuse a `--cov` value that makes coverage import a package.

    coverage reads a `--cov` value that is not a directory as a package name
    and looks it up with `importlib.util.find_spec`, which imports every parent
    of a dotted name first: `--cov=pkg.x` imports `pkg` and runs its top-level
    code before a test is collected, the reach `-p` is refused for. The
    editable install puts the checkout on `sys.path`, so an untracked `pkg/`
    at the root is enough (pytest 9.1.1, pytest-cov 7.1.0, coverage 7.16.2).

    Whether the value is a directory is decided where pytest runs, which the
    command can move (`cd tests && pytest --cov=x.y`), so the filesystem is not
    consulted. A name with no dot has no parent to import. A value starting
    `./` or `../` (or `.`/`..` itself) is a path, and if coverage does look it
    up as a name, `find_spec` refuses a leading dot without a package and
    imports nothing. `--cov=goodreads_mcp`, the spelling CI uses, has no dot.
    """
    if "." in value and not (
        value in (".", "..") or value.startswith(("./", "../"))
    ):
        raise Denied(
            f"`--cov {value}` names a dotted package, and coverage imports the "
            "parents of a dotted name to find it before it runs anything; "
            "name an undotted package (`--cov=goodreads_mcp`) or a path "
            "starting `./` or `../`"
        )


# `git diff` and `git log` options that read or write outside the repository.
# Git rejects every abbreviation of these, so exact matching is enough: checked
# against git 2.55.0, where `--no-inde`, `--outpu` and `--outp` are all
# "ambiguous option" (`--no-indent-heuristic` and `--output-indicator-context`
# stand next to them) and `--orderfil` is "unknown option". `--output` is worth
# the entry even though git then exits 129 on the separate-value form, because
# it creates the file before it complains: `git diff --output /tmp/x HEAD`
# leaves /tmp/x truncated and exits non-zero.
_GIT_DENIED = {"--no-index", "--output", "--output-file", "--orderfile"}

# `-O<file>` is `--orderfile` spelled short, and git takes it clustered behind
# other short options (`-pO/etc/passwd` runs; only the value has to be attached
# to the letter), so the letter is looked for all through a cluster, up to the
# first letter whose value is the rest of it, rather than only at its head.
# It makes git open a path of the caller's choosing to read sort patterns out
# of it. That is a narrower reach than the entries above --
# the file orders the diff and is never printed, so it discloses nothing by
# itself -- but it is the same kind of reach, an option naming a path outside
# the repository, and it belongs with them rather than in a second category.
# Decided in #125 to keep it refused: refusing it costs nothing.
_GIT_DENIED_SHORT = "O"

# Short options whose value is the rest of their cluster. Git stops reading a
# cluster as options at the first of these, so the `-O` scan stops there too:
# `-SFOO` searches for FOO and `-pSO/x` searches for `O/x`, and neither opens
# an order file. Checked against git 2.55.0 in `git diff` and `git log` --
# `-<letter>O<path>` never read <path> as an order file for any letter here --
# and replayed against real git by tests/test_agent_permissions.py. A letter
# that is a flag in either verb (`-u` is `--patch` in diff) must not be here,
# or `-uO<path>` would read the path past a scan that stopped at it.
_GIT_SHORT_VALUED = frozenset("SGIlnUMCBXL")

# Options that take the next word as their value when none is attached. That
# word is a value, not an operand, so the outside-the-checkout rule skips it:
# `git log --decorate-refs /foo` names a ref pattern, not a path. Only options
# whose value is required belong here. `--relative`, `--stat`, `-U` and the
# other optional-value options take an attached value only, and the next word
# stays an operand -- `git diff --relative <outside> <inside>` prints the
# outside file. Per verb, because `-L` and `--decorate-refs` are log options
# and `git diff` reads the word after them as a path. Checked against git
# 2.55.0 and replayed against real git by tests/test_agent_permissions.py.
_GIT_VALUE_NEXT_DIFF = frozenset(
    {
        "-S",
        "-G",
        "-I",
        "--author",
        "--committer",
        "--grep",
        "--anchored",
        "--find-object",
        "--ignore-matching-lines",
        "--line-prefix",
        "--src-prefix",
        "--dst-prefix",
        "--rotate-to",
        "--skip-to",
        "--word-diff-regex",
    }
)
_GIT_VALUE_NEXT = {
    "git diff": _GIT_VALUE_NEXT_DIFF,
    "git log": _GIT_VALUE_NEXT_DIFF
    | {"-L", "--decorate-refs", "--decorate-refs-exclude"},
    "git status": frozenset(),
}

# Shell operator characters. Any token made only of these is an operator; the
# ones with `<` or `>` are redirections, the rest separate simple commands.
_PUNCTUATION = "();<>|&\n"
_FD_DUP = {">&", "<&"}

# Characters that make a token stand for something other than itself by the
# time the shell has finished with it: `$` and a backtick substitute unknown
# text, and `{` `}` brace-expand, which assembles a denied flag out of a token
# that does not contain one.
_OPAQUE = ("$", "`", "{", "}")

# A command substitution is the one opaque construct that does not stay inside
# the token it starts in: `$(` puts a `(` in the stream, which splits simple
# commands here but not in a shell, and a backtick leaves the words between the
# pair standing where the verb or its arguments go. Either way the token the
# scan above would have caught ends up in a different simple command from the
# guarded verb -- `FOO=$(...) pytest -q` reached the guard as a bare
# `pytest -q`. So the whole string is checked for one, whenever a guarded verb
# is anywhere in it.
_SUBSTITUTION_RE = re.compile(r"\$\(|`")
_GUARDED_WORD_RE = re.compile(r"\b(py\.?test|git)\b")

# A guarded name the shell builds before it looks it up. Bash takes quotes,
# backslashes and an empty `$""` out of a word and expands its braces, and in a
# path its globs, so `g""it`, `g\it`, `g$""it`, `g{,}it`, `{git,diff}` and
# `/usr/bin/g?t` all run git. The lexer here takes quotes out of the words it
# reads, but a command string a program hands to a shell (`sh -c 'g""it diff
# ...'`) is one word to it, and braces and globs it leaves alone, so each check
# that looked for `git` or `pytest` spelled out let these through (#404). A name built
# from a variable (`G=gi; ${G}t diff ...`) is still not followed. A glob in a
# path names the program it matches. A glob without a `/` is matched against
# the files in the working directory and the first match is then looked up on
# the PATH, so after `touch git`, `g?t diff ...` runs git; with more matches
# the rest become its first arguments (`touch git grep; g* ...` runs `git grep
# ...`). Which program that is depends on files this guard cannot see, so such
# a name is refused rather than read. A word that is wildcards only (`*`,
# `???`) is refused in command position too, but is not looked for anywhere
# else: it stands for every file, and `ls *` would read as `git`.
_SHELL_QUOTING_RE = re.compile(r"[\"'\\$]")
_SPELLING_RE = re.compile(r"[\"'\\${},]")
_BRACE_GROUP_RE = re.compile(r"\{([^{}]*,[^{}]*)\}")
_GLOB_RE = re.compile(r"[*?[]")
_BUILT_NAME_RE = re.compile(r"[\"'\\${}*?[]")
_STRING_WORD_RE = re.compile(r"[\s();<>|&=]+")
_ALL_WILDCARD_RE = re.compile(r"(?:[*?]|\[[^]]*\])+")
# A wrapper's options and the values they take, which come before the command
# it runs: `timeout 5 *` and `nice -n 5 *` run whatever `*` matches first.
_WRAPPER_VALUE_RE = re.compile(r"-.*|\d+(?:\.\d+)?[smhd]?")
# A glob longer than this is not matched: compiling one is what takes the time,
# and a 330 KB path glob kept the hook past its 10-second timeout, after which
# Claude Code runs the command unchecked. No file name is this long, so such a
# word is read as one that could name a guarded program.
_MAX_GLOB_NAME = 255
# A word with more brace alternatives than this is read only with its braces
# and commas taken out; the expansions grow with the product of the groups.
_MAX_BRACE_FORMS = 32

# Bash decodes escapes inside `$'...'` before it looks a name up, so
# `$'\x67it'`, `$'\147it'` and `$'\u0067it'` all run git (#406). The lexer
# reads `$'...'` as a plain single-quoted string with a `$` in front, which
# left the escapes in the word and matched no guarded name. Each `$'...'` is
# rewritten as the single-quoted string bash would make of it before anything
# else reads the command: `\xHH`, `\NNN` (octal), `\uHHHH`, `\UHHHHHHHH`,
# `\cX` and the C letter escapes are decoded, `\\`, `\'`, `\"` and `\?` stand
# for the character, and any other backslash is kept, as bash keeps it. A `\'`
# does not end the string, and a NUL ends what bash keeps of it.
_ANSI_C_LETTERS = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
    "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?",
}
_ANSI_C_ESCAPE_RE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})"
    r"|([0-7]{1,3})|c(\\\\|[\s\S])|([\s\S]))"
)
# A `$'...'` anywhere in the text, inside double quotes too. Bash leaves one
# there alone, but inside a `"$(...)"` it does not, so the checks that only
# ask whether a guarded name could be in the text read every one.
_ANSI_C_ANYWHERE_RE = re.compile(r"\$'((?:[^'\\]|\\[\s\S])*)'")


def _ansi_c_escape(match: re.Match[str]) -> str:
    hex2, hex4, hex8, octal, control, letter = match.groups()
    if hex2 is not None:
        return chr(int(hex2, 16))
    if hex4 is not None or hex8 is not None:
        code = int(hex4 if hex4 is not None else hex8, 16)
        return chr(code) if code <= 0x10FFFF else match.group()
    if octal is not None:
        return chr(int(octal, 8) & 0xFF)
    if control is not None:
        return "\x7f" if control == "?" else chr(ord(control[-1]) & 0x1F)
    return _ANSI_C_LETTERS.get(letter, match.group())


def _ansi_c_body(body: str) -> str:
    """The text bash makes of the body of a `$'...'` string."""
    return _ANSI_C_ESCAPE_RE.sub(_ansi_c_escape, body).split("\0", 1)[0]


def _ansi_c_end(command: str, start: int) -> int:
    """Index of the `'` that closes a `$'...'` body starting at `start`, or
    `len(command)` when none does. A backslash escapes the character after it,
    so `\\'` does not end the string."""
    i = start
    while i < len(command) and command[i] != "'":
        i += 2 if command[i] == "\\" else 1
    return min(i, len(command))


def _decode_ansi_c(command: str) -> str:
    """`command` with each `$'...'` the shell decodes rewritten as the
    single-quoted string it decodes to. One inside quotes, or after a `\\`, is
    left as typed, as bash leaves it. An unterminated one stays unterminated,
    so the lexer still refuses to read it."""
    if "$'" not in command:
        return command
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote == "'":
            quote = "" if ch == "'" else quote
            out.append(ch)
        elif ch == "\\":
            out.append(command[i : i + 2])
            i += 1
        elif quote:
            quote = "" if ch == '"' else quote
            out.append(ch)
        elif command.startswith("$$", i):
            out.append("$$")  # the shell's PID, then whatever follows it
            i += 1
        elif command.startswith("$'", i):
            end = _ansi_c_end(command, i + 2)
            body = _ansi_c_body(command[i + 2 : end]).replace("'", "'\\''")
            out.append("'" + body + ("'" if end < len(command) else ""))
            i = end
        else:
            quote = ch if ch in "'\"" else quote
            out.append(ch)
        i += 1
    return "".join(out)


def _decode_ansi_c_anywhere(text: str) -> str:
    """`text` with every `$'...'` replaced by its decoded body, quoted or not."""
    if "$'" not in text:
        return text
    return _ANSI_C_ANYWHERE_RE.sub(lambda m: _ansi_c_body(m.group(1)), text)


def _guarded_spelling(word: str) -> str | None:
    """The guarded name the shell could run from this command word, if any:
    `git` or `pytest` when a glob in a path matches it, `{` when braces or
    quoting build it, `*` when a glob without a `/` could match it. A name
    spelled plainly is read by the callers."""
    if not _BUILT_NAME_RE.search(word):
        return None
    plain = _SHELL_QUOTING_RE.sub("", word)
    forms = [plain, re.sub(r"[{},]", "", plain)]
    pending = [plain]
    while pending and len(forms) < _MAX_BRACE_FORMS:
        form = pending.pop()
        group = _BRACE_GROUP_RE.search(form)
        if group is None:
            continue
        for alternative in group.group(1).split(",")[:_MAX_BRACE_FORMS]:
            expanded = form[: group.start()] + alternative + form[group.end() :]
            forms.append(expanded)
            pending.append(expanded)
    for form in forms:
        if form.split() != [form]:
            continue  # a word with a space in it names no program
        name = form.rsplit("/", 1)[-1]
        if name in ("git", "pytest"):
            return "{" if name != word.rsplit("/", 1)[-1] else name
        if not _GLOB_RE.search(name):
            continue
        if len(name) > _MAX_GLOB_NAME:
            return "*"
        for guarded in ("git", "pytest"):
            if fnmatch.fnmatchcase(guarded, name):
                return guarded if "/" in form else "*"
    return None


def _could_name_guarded(word: str) -> bool:
    """Whether the shell could run `git` or `pytest` from this command word.
    A word of wildcards only is left out: it matches every name."""
    return _guarded_spelling(word) is not None and not _ALL_WILDCARD_RE.fullmatch(
        _SPELLING_RE.sub("", word)
    )


def _wrapped_word(words: list[str]) -> str:
    """The word a wrapper would run, read past its options, the numbers they
    take and any assignments; `""` when there is none. Only a wildcard there is
    looked at, so an option value read as the command costs nothing."""
    for word in words:
        if not (_WRAPPER_VALUE_RE.fullmatch(word) or _ASSIGNMENT_RE.match(word)):
            return word
    return ""


def _names_guarded(text: str, pattern: re.Pattern[str] = _GUARDED_WORD_RE) -> bool:
    """Whether a shell handed `text` could run a guarded command: `pattern`
    found as typed or with the quoting the shell takes out removed, or a word
    the shell would expand into a guarded name. Read with each `$'...'`
    decoded too (#406), and with each extglob group written as the `*` it
    matches no more than (`/usr/bin/g@(i)t` is `/usr/bin/g*t`)."""
    decoded = _decode_ansi_c_anywhere(text)
    forms = [text] if decoded == text else [text, decoded]
    for form in list(forms):
        flattened = form
        while _EXTGLOB_GROUP_RE.search(flattened):
            _spend()
            flattened = _EXTGLOB_GROUP_RE.sub("*", flattened)
        if flattened != form:
            forms.append(flattened)
    return any(
        pattern.search(form)
        or pattern.search(_SPELLING_RE.sub("", form))
        or any(
            _could_name_guarded(word)
            for word in _STRING_WORD_RE.split(form)
            if _BUILT_NAME_RE.search(word)
        )
        for form in forms
    )


# An innermost extglob group, which `_names_guarded` reads as `*`. Quotes are
# not taken into account here: reading a quoted group as `*` only means a
# string is checked that need not have been. See `_EXTGLOB_OPENERS`.
_EXTGLOB_GROUP_RE = re.compile(r"[@?*+!]\([^()]*\)")

# A word as typed, before the shell takes quotes and backslashes out of it.
# Claude Code's matcher finds a wrapper in the text as typed, cutting the
# command word at its last `/` or `\`, and bash does not: an unquoted `\`
# escapes the next character and goes away, so `/usr/bin\timeout 5 pytest -q
# >out` is the file `/usr/bintimeout` to bash -- not found, exit 127, but `out`
# is truncated first -- while the matcher steps over `timeout` and matches
# `pytest *`. The lexer has already dropped the backslash, so the word it hands
# on is `/usr/bintimeout`, no wrapper and no guarded verb. The command word is
# looked for in the words as typed instead. Only the command word: the matcher
# steps over wrappers there and nowhere else, so `git log --grep='x\nohup'` is
# an ordinary argument.


def _raw_tokens(command: str) -> list[str]:
    """Split the way `_tokenise` does, keeping each word as typed.

    Quotes and backslashes stay in the word; a quoted or escaped character
    does not end it or start an operator.

    Whether the last token is an operator is kept as it is built rather than
    read back from the token: a run of `(` is one token, and reading the
    whole of it again at every character made a 40 KB run keep the hook past
    its 10-second timeout, after which Claude Code runs the command
    unchecked (`git diff --no-index /dev/null ./.env #((((...`).
    """
    tokens: list[str] = []
    word: list[str] = []
    quote = ""
    operator_last = False
    i = 0
    while i < len(command):
        _spend()
        ch = command[i]
        if quote:
            word.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(command):
                i += 1
                word.append(command[i])
            elif ch == quote:
                quote = ""
        elif ch == "\\":
            word.append(command[i : i + 2])
            i += 1
        elif ch in "'\"":
            quote = ch
            word.append(ch)
        elif ch in " \t\r" or ch in _PUNCTUATION:
            if word:
                tokens.append("".join(word))
                word = []
                operator_last = False
            if ch in _PUNCTUATION:
                if operator_last and command[i - 1] == tokens[-1][-1]:
                    tokens[-1] += ch
                else:
                    tokens.append(ch)
                operator_last = True
        else:
            word.append(ch)
        i += 1
    if word:
        tokens.append("".join(word))
    return tokens


def _backslash_wrapper(command: str) -> str | None:
    """Return a command word as typed that has a `\\` and reads as a wrapper.

    Only where a guarded word is in the same simple command.
    """
    for words in _simple_commands(_raw_tokens(command)):
        words, _ = _split_redirections(words)
        while words and (words[0] == "noglob" or _ASSIGNMENT_RE.match(words[0])):
            words.pop(0)
        if (
            words
            and "\\" in words[0]
            and re.split(r"[\\/]", words[0].strip("'\""))[-1] in _WRAPPERS
            and _GUARDED_WORD_RE.search(" ".join(words))
        ):
            return words[0]
    return None


# Glob metacharacters. A path may carry them -- `pytest tests/test_*.py`,
# `git diff -- '*.py'` -- and a glob cannot walk a path out of the directory
# its literal prefix names, so paths are left alone. An option never carries
# them, and a glob standing where an option goes matches whatever the
# filesystem happens to hold, including a file named after a denied flag.
_GLOB = ("*", "?", "[", "]")

# A glob at the very start of a word is the other way in. Nothing literal
# comes before it, so it can expand to any name in the directory, and a name
# that starts with `-` or `@` is then read as an option or as a pytest argument
# file. With a file named `@.env` in the checkout, `pytest -k [@].env tests`
# printed `.env`'s first line; with one named `--output=pwned`, `git diff *`
# wrote `pwned` (#197).
_GLOB_START = ("*", "?", "[")


class Denied(Exception):
    """Raised with the reason a command is refused."""


class _OverBudget(Exception):
    """Raised when a decision outlasts `_BUDGET_SECONDS`.

    Not a `Denied`: the handlers that reword a `Denied` for the command that
    carried it would credit the refusal to that command. `decide` returns it
    as the reason once it has reached the outermost call.
    """


def _spend() -> None:
    if _deadline is not None and time.monotonic() > _deadline:
        raise _OverBudget(
            f"the guard could not finish checking this command within "
            f"{_BUDGET_SECONDS:g} seconds, and Claude Code runs a command whose "
            "hook times out, so it is refused rather than left half-read. "
            "Split it into shorter commands"
        )


# ---------------------------------------------------------------- tokenising


def _tokenise(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = " \t\r"  # newline is a separator, not whitespace
    lexer.whitespace_split = True
    # `shlex` treats `#` as a comment anywhere, a shell only at the start of a
    # word. Dropping the rest of `--ignore=z#z /tmp/evil.py` would hide from
    # the guard exactly the part the shell goes on to run.
    lexer.commenters = ""
    tokens = list(lexer)
    # Quote removal makes a quoted or escaped `'<('`, `')'`, `'<'` or `';'`
    # the same token as the real operator. On the joined reading, keep such a
    # word as it was typed so it is a plain word that opens, closes,
    # redirects or separates nothing: bash passes `local '<' $n=/tmp` the
    # `'<'` as an argument and still assigns `$n`. A backslash-newline is the
    # exception: bash removes it, and main reads it as the newline token.
    # `_raw_tokens` splits the same way and keeps each word as typed, so the
    # two line up word for word. Even if they did not, only the joined reading
    # would read them; the plain reading keeps main's tokens unchanged.
    if _split_mode == "joined":
        tokens = [
            typed if _is_operator(token) and typed != "\\\n" else token
            for token, typed in zip(tokens, _raw_tokens(command))
        ]
    return tokens


def _is_operator(token: str) -> bool:
    return bool(token) and all(ch in _PUNCTUATION for ch in token)


def _is_redirection(token: str) -> bool:
    """Any operator with `<` or `>` in it, so `>|` and `&>` count as one too."""
    return "<" in token or ">" in token


# Which splitting `_simple_commands` uses on this pass of `decide()`. The
# guard runs every check twice and refuses when either pass refuses (see
# `decide`), so a gap in one splitting is covered by the other.
_split_mode: str = "joined"


def _simple_commands(tokens: list[str]) -> list[list[str]]:
    """Split on separators, the way the current pass of `decide()` reads them."""
    if _split_mode == "plain":
        return _simple_commands_plain(tokens)
    return _simple_commands_joined(tokens)


def _simple_commands_plain(tokens: list[str]) -> list[list[str]]:
    """Split on every separator, `(` and `)` included. Redirection operators
    stay in their command.

    Every command inside a process substitution or a compound command is a
    segment of its own, so each is checked on its own; the words written after
    a substitution's `)` become a segment of their own too, which is why the
    joined pass below exists.
    """
    commands: list[list[str]] = [[]]
    for token in tokens:
        if _is_operator(token) and not _is_redirection(token):
            commands.append([])
            continue
        commands[-1].append(token)
    return [c for c in commands if c]


def _simple_commands_joined(tokens: list[str]) -> list[list[str]]:
    """Split on separators. Redirection operators stay in their command.

    A process substitution (`<(...)`, `>(...)`) is one word of the command it
    stands in: the commands inside it become segments of their own, checked as
    before, but the command that holds the substitution keeps its `<(` and the
    `)` that closes it and carries on with the words written after it.
    Splitting at that `)` made `unset x <(:) $n` two segments, and the name
    after the substitution was read by nothing.

    Inside a `case ... esac` that sits in a substitution, `(` and `)` are
    pattern punctuation, not grouping: `<(case x in x) cd /tmp;; esac)` and
    `<(case x in (x) cd /tmp;; esac)`. There they only separate segments, as
    every `(` and `)` did before, so a pattern's `)` cannot close the
    substitution early and fold `cd /tmp` into another command's words.
    """
    commands: list[list[str]] = [[]]
    current = commands[0]
    # One entry per `(` still open inside a process substitution: the command
    # to return to when its `)` arrives, whether it was a `<(` / `>(`, and how
    # many `case` words opened at command position in it are still unclosed.
    stack: list[list] = []

    def start() -> list[str]:
        commands.append([])
        return commands[-1]

    def operator(text: str, here: list[str]) -> list[str]:
        if not text:
            return here
        if _is_redirection(text):
            here.append(text)
            return here
        return start()

    for token in tokens:
        if token in _PROCESS_OPENERS:
            current.append(token)
            stack.append([current, True, 0])
            current = start()
        elif not _is_operator(token):
            # Command position: nothing in the segment yet, or only keywords
            # that lead a command (`then case`, `do case`, `{ case`, `! case`).
            if stack and all(w in _LEADING_KEYWORDS for w in current):
                if token == "case":
                    stack[-1][2] += 1
                elif token == "esac" and stack[-1][2]:
                    stack[-1][2] -= 1
            current.append(token)
        else:
            # An operator, read one `(` or `)` at a time. Outside every
            # substitution each one is a plain separator, as in main.
            pending = ""
            for ch in token:
                if ch not in "()":
                    pending += ch
                    continue
                current = operator(pending, current)
                pending = ""
                if not stack or stack[-1][2]:
                    # Outside every substitution, or a case pattern's
                    # punctuation inside one: a plain separator.
                    current = start()
                elif ch == "(":
                    stack.append([current, False, 0])
                    current = start()
                else:
                    current, is_process, _ = stack.pop()
                    if is_process:
                        current.append(")")
            current = operator(pending, current)
    return [c for c in commands if c]


_PROCESS_OPENERS = ("<(", ">(")


def _split_redirections(words: list[str]) -> tuple[list[str], list[str]]:
    """Separate a simple command's words from the redirections written in it.

    Returned rather than refused on the spot, because the reason names the
    verb and the verb is not known until the words are read -- which is the
    bug this replaced. A redirection may stand anywhere in a simple command,
    the command name included: bash reads `>out git diff HEAD` and
    `git diff HEAD >out` as the same command. The operator used to be left
    where it was and the words scanned from the front, so a leading one was
    read as the command's name, `_check_command` fell through its `else` and
    returned, and the redirection was never charged to anything.

    A file-descriptor duplication (`2>&1`, `>&-`) names no path and is dropped
    along with its operand; every other form is collected, spelled the way it
    was written so the refusal can quote it.
    """

    out: list[str] = []
    found: list[str] = []
    i = 0
    while i < len(words):
        token = words[i]
        if _is_operator(token):
            nxt = words[i + 1] if i + 1 < len(words) else ""
            if token in _FD_DUP and (nxt.isdigit() or nxt == "-"):
                if out and out[-1].isdigit():
                    out.pop()  # the `2` of `2>&1`
                i += 2
                continue
            descriptor = out.pop() if out and out[-1].isdigit() else ""
            found.append(f"{descriptor}{token}{nxt}")
            i += 2
            continue
        out.append(token)
        i += 1
    return out, found


# ------------------------------------------------------------------- pytest


def _check_pytest(args: list[str], cwd: Path) -> None:
    # pytest's parser reads any word that starts with `@` as a file of further
    # arguments (argparse `fromfile_prefix_chars`), wherever the word stands:
    # an option's value, or after `--`. The guard never reads that file, so
    # `-k @.env` printed `.env`'s first line in pytest's error, and a file
    # naming `/tmp/x/test_a.py` or `--junitxml=...` passed every check below.
    for token in args:
        if token.startswith("@"):
            raise Denied(
                f"`{token}` is a pytest argument file: pytest reads the named "
                "file as more arguments, which the guard cannot check"
            )
        # A word the shell expands can become one: `[@].env` is `@.env` once
        # a file of that name exists. No test path or `-k`/`-m` expression
        # here starts with a glob, and a path that does resolves outside
        # tests/ anyway.
        if token.startswith(_GLOB_START):
            raise Denied(
                f"pytest with a word that starts with a glob (`{token}`): the "
                "shell can expand it to a name starting with `@` or `-`, which "
                "pytest reads as an argument file or an option the guard "
                "never saw"
            )
    positional: list[str] = []
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            positional.extend(args[i + 1 :])
            break
        if token.startswith("--"):
            name, eq, value = token.partition("=")
            if name not in _PYTEST_LONG:
                raise Denied(
                    f"pytest option `{name}` is not on the guard's safe list "
                    "(.claude/hooks/guard-bash.py); options that load code, "
                    "relocate collection or write files are refused"
                )
            if _PYTEST_LONG[name] and not eq:
                if name in _PYTEST_OPTIONAL_VALUE and (
                    i + 1 >= len(args) or args[i + 1].startswith("-")
                ):
                    i += 1
                    continue
                i += 1
                value = args[i] if i < len(args) else ""
            if name == "--pythonwarnings":
                _check_warning_filter(value)
            if name == "--cov":
                _check_cov_source(value)
            if name == "--cov-report" and not _COV_REPORT_RE.match(value):
                raise Denied(
                    f"`--cov-report={value}` writes files; only the terminal "
                    "reporters (`term`, `term-missing`) are allowed"
                )
            i += 1
            continue
        if token.startswith("-") and len(token) > 1:
            # A cluster of short flags (`-xvs`), possibly ending in one that
            # takes a value (`-kexpr`, or `-k expr` if nothing follows).
            rest = token[1:]
            while rest:
                flag, rest = rest[0], rest[1:]
                if flag == "p":
                    # `-p no:name` disables a plugin and loads nothing; any
                    # other value names a module to import.
                    value = rest or (args[i + 1] if i + 1 < len(args) else "")
                    if not value.startswith("no:"):
                        raise Denied(
                            f"`-p {value}` imports a module as a pytest plugin"
                        )
                    if not rest:
                        i += 1
                    break
                if flag not in _PYTEST_SHORT:
                    raise Denied(
                        f"pytest option `-{flag}` is not on the guard's safe "
                        "list (.claude/hooks/guard-bash.py); options that load "
                        "code, relocate collection or write files are refused"
                    )
                if _PYTEST_SHORT[flag]:
                    if flag == "W":
                        _check_warning_filter(
                            rest or (args[i + 1] if i + 1 < len(args) else "")
                        )
                    if not rest:
                        i += 1  # the value is the next token
                    break
            i += 1
            continue
        positional.append(token)
        i += 1

    for path in positional:
        target = path.split("::", 1)[0]
        resolved = (cwd / target).resolve()
        if resolved != _TESTS_DIR and _TESTS_DIR not in resolved.parents:
            raise Denied(
                f"pytest would collect `{path}`, which is outside tests/; "
                "pytest imports what it collects, so a path outside the suite "
                "is arbitrary code execution"
            )


# ---------------------------------------------------------------------- git


def _is_outside_repo(word: str, cwd: Path) -> bool:
    """Whether an operand of a git command names a path outside the checkout.

    The caller decides which words are operands. A leading `~` is outside by
    definition, because bash expands it to a home directory before git runs
    and never to a path under this checkout, so the answer must not depend on
    where `HOME` points or whether it is set.
    """

    # Each operand costs a walk of the filesystem, so a long operand list is
    # where a command spends its budget (`_BUDGET_SECONDS`).
    _spend()
    if word.startswith("~"):
        return True
    try:
        return not (cwd / word).resolve().is_relative_to(_PROJECT_DIR)
    except (ValueError, RuntimeError, OSError):
        return True


def _is_project_root(word: str) -> bool:
    """Whether `word` is the project root spelled as an absolute path, the one
    directory no link made earlier in the string can stand in for."""
    return word.startswith("/") and Path(word).resolve() == _PROJECT_DIR.resolve()


def _names_an_orderfile(token: str) -> bool:
    """Whether a short-option cluster holds `-O`, read the way git reads it.

    Letters are options until the first one whose value is the rest of the
    cluster; an `O` inside that value is text. `git diff -SFOO HEAD` searches
    for FOO and opens no order file.
    """
    if not token.startswith("-") or token.startswith("--"):
        return False
    for letter in token[1:]:
        if letter == _GIT_DENIED_SHORT:
            return True
        if letter in _GIT_SHORT_VALUED:
            return False
    return False


def _check_git(verb: str, args: list[str], cwd: Path) -> None:
    takes_value = _GIT_VALUE_NEXT[verb]
    after_dashdash = False
    value_next = False
    # The two name checks run on every word, a value included: a value that
    # happens to spell a denied option is refused, which costs nothing, and
    # an entry wrongly in `_GIT_VALUE_NEXT` then cannot hide one.
    for token in args:
        name = token.partition("=")[0]
        if name in _GIT_DENIED:
            raise Denied(
                f"`{verb} {name}` reaches outside the repository "
                "(`--no-index` reads any file, `--output` writes one)"
            )
        if _names_an_orderfile(token):
            raise Denied(
                f"`{verb} {token}` reaches outside the repository: `-O` is "
                "`--orderfile` spelled short, and git reads the path attached "
                "to it"
            )
        # Before `--`, a word the shell expands can become an option:
        # `git diff *` with a file named `--output=pwned` in the checkout
        # wrote `pwned` (git 2.47.3). After `--` every word is a path, so
        # `git diff -- '*.py'` is left alone.
        if not after_dashdash and token.startswith(_GLOB_START):
            raise Denied(
                f"`{verb} {token}`: a word that starts with a glob can expand "
                "to a file named like an option (`--output=...`), which git "
                "would obey. Put the pattern after `--`"
            )
        if value_next:
            # `--grep /x`: the option's value, which git never reads as a path.
            value_next = False
            continue
        if not after_dashdash:
            if token == "--":
                after_dashdash = True
                continue
            if token.startswith("-"):
                value_next = token in takes_value
                continue
        # Every word after `--` is an operand, whatever it begins with: with a
        # directory named `-` in the checkout, `git diff -- -/../../x .env`
        # prints x (git 2.55.0).
        #
        # Decided in #125: the rule is wide. Any operand outside the checkout
        # is refused on all three verbs, not only the two-path form that makes
        # `git diff` go `--no-index`. It is simpler to state and errs the safe
        # way. What it costs is `git diff ../other-repo/file`, which is rare,
        # and a person can run it.
        if _is_outside_repo(token, cwd):
            raise Denied(
                f"`{verb} {token}` names a path outside the repository, which "
                "is `--no-index` without the option: given two paths with at "
                "least one outside the working tree, `git diff` prints both "
                "files whole and no option appears on the command line for "
                "the denied-option list above to match. Verified against git "
                "2.55.0 -- `git diff .env /etc/hostname` printed `.env`, which "
                "`Read(./.env)` exists to withhold, and the string starts "
                "`git diff ` so `Bash(git diff *)` approves it with no prompt. "
                "Read a file with the Read tool, which the deny list governs"
            )


# `.claude/settings.json` sets `safe.bareRepository=explicit` through the
# `GIT_CONFIG_*` env, so git refuses a bare repository it finds by itself: one
# a branch committed as ordinary files, whose config can name a program
# (`diff.*.textconv`) for `git log -p` to run. `explicit` allows a repository
# that is named, and these global options name one (#462): `git --git-dir=evil
# log -p`, and `git --bare log -p` run inside the folder, both ran the planted
# program with the setting in place (git 2.47.3). `--work-tree` moves the files
# git reads out of the checkout. The env spellings go with them. Git matches
# these option names exactly, not by prefix.
_GIT_NAMED_REPO = frozenset({"--git-dir", "--work-tree", "--bare"})
_GIT_NAMED_REPO_ENV = frozenset({"GIT_DIR", "GIT_WORK_TREE"})

# Global options that take the next word as their value when none is
# attached, so the walk below does not read that value as the subcommand.
# `--attr-source` was missing: the walk read its value as the subcommand and
# stopped, so `git --attr-source HEAD --git-dir=evil log -p` ran the planted
# program (#465). `--shallow-file` takes the next word too, but it is refused
# outright below, so the walk never steps over it.
_GIT_GLOBAL_VALUE_NEXT = frozenset(
    {"-C", "-c", "--namespace", "--config-env", "--super-prefix", "--attr-source"}
)

# The config sections a `-c` or `--config-env` before the subcommand may set.
# An allow list, as `SAFE_ENV` is, because the keys that name a program are
# too many to list (`diff.external`, `core.fsmonitor`, `core.pager`,
# `diff.<driver>.textconv`, `include.path`, ...), and a deny list of the ones
# thought of so far admits the rest (#556). No key in these names a program
# or a file git loads.
_GIT_SAFE_CONFIG_SECTIONS = frozenset({"color", "user", "branch"})


def _check_git_globals(
    words: list[str], env: list[str], cwd: Path, made: bool
) -> tuple[int, Path]:
    """Refuse the git global options that undo `safe.bareRepository` (#462).

    Read on every git command, whatever its subcommand: a global option puts
    `git -c` or `git --git-dir` at the front, so no allow rule matches in the
    default mode, but bypass and auto modes prompt for nothing.

    `-c` and `--config-env` set a key at command scope, which wins over the
    `GIT_CONFIG_*` env, so `git -c safe.bareRepository=all -C evil log -p`
    ran the planted program too. Any key in the `safe` section is refused,
    in any case, because git reads section and key names in any case.

    `-C dir` runs git from `dir`, so its operands are paths there:
    `git -C /tmp diff -- x .env` printed `/tmp/.env` (#470). A directory
    outside the checkout is refused, and one inside it is where the
    subcommand's operands are resolved. After a command that may have made a
    link (`made`, see `_directory_change`), only the project root, spelled as
    an absolute path, is taken (#487). Returns the index of the subcommand
    (`len(words)` when there is none) and the directory git runs in.
    """
    here = cwd
    for assignment in env:
        if _ASSIGNMENT_RE.match(assignment).group(1) in _GIT_NAMED_REPO_ENV:
            raise Denied(
                f"`{assignment.partition('=')[0]}=...` in front of git names "
                "the repository, which changes what it loads: "
                "safe.bareRepository=explicit (.claude/settings.json) allows a "
                "named bare repository, so one a branch planted would load its "
                "config and run its diff textconv program. Run git from the "
                "project without it"
            )
    i = 1
    while i < len(words):
        _spend()
        word = words[i]
        if not word.startswith("-"):
            return i, here  # the subcommand: what follows is its own, not git's
        option, eq, value = word.partition("=")
        if word == "-C":
            directory = next(iter(words[i + 1 :]), "")
            if made and not _is_project_root(directory):
                raise Denied(
                    f"`git -C {directory}` after a command that may have made "
                    "a link: the guard reads the path before the string runs, "
                    "so `ln -s / t && git -C t diff -- etc/passwd "
                    "etc/hostname` would run git in /. Run git as a command "
                    "of its own"
                )
            if _is_outside_repo(directory, here):
                raise Denied(
                    f"`git -C {directory}` runs git from a directory outside "
                    "the repository, so its operands name files there: "
                    "`git -C /tmp diff -- x .env` printed /tmp/.env past the "
                    "Read(./.env) deny rule. Run git from the project, and "
                    "read a file with the Read tool"
                )
            here = here / directory
        if option == "--shallow-file":
            raise Denied(
                "`git --shallow-file` reads the file it names as git's list of "
                "shallow commits and prints a line it cannot parse, so "
                "`git --shallow-file .env log -1` printed .env's first line "
                "past the Read(./.env) deny rule; its value also hid the "
                "options after it from this check (#465). Run git without it"
            )
        if option in _GIT_NAMED_REPO:
            raise Denied(
                f"`git {option}` names the repository or work tree: "
                "safe.bareRepository=explicit (.claude/settings.json) allows a "
                "named bare repository, so one a branch planted would load its "
                "config and run its diff textconv program. Run git from the "
                "project without it"
            )
        if option in ("-c", "--config-env"):
            key = value if eq else next(iter(words[i + 1 :]), "")
            if key.lower().startswith("safe."):
                raise Denied(
                    f"`git {option} {key}` overrides the safe.* setting in "
                    ".claude/settings.json that stops a committed bare "
                    "repository from running a program: config set on the "
                    "command line wins over the settings env. Run git "
                    "without it"
                )
            section = key.partition(".")[0].lower()
            if key and section not in _GIT_SAFE_CONFIG_SECTIONS:
                raise Denied(
                    f"`git {option} {key}` sets configuration for this command, "
                    "and many keys name a program git runs: `-c "
                    "diff.external=prog` runs prog once per changed file and "
                    "`-c core.fsmonitor=prog` runs it before `git status` or "
                    "`git diff` compares the work tree. Only the sections "
                    f"{', '.join(sorted(_GIT_SAFE_CONFIG_SECTIONS))} are "
                    "allowed here. Run git without it"
                )
        i += 2 if word in _GIT_GLOBAL_VALUE_NEXT else 1
    return len(words), here


# --------------------------------------------------------------------- driver


def _starts_guarded(words: list[str]) -> bool:
    """Whether these words start with a command this guard checks."""
    name = words[0].rpartition("/")[2]
    return (
        name in ("git", "pytest")
        or bool(_PYTEST_NAME_RE.match(name))
        or bool(_PYTHON_RE.match(name) and words[1:3] == ["-m", "pytest"])
        # A bare glob with nothing after it is an argument (`ls g*`): it can
        # make the command only from the names of files it matches.
        or (_could_name_guarded(words[0]) and (len(words) > 1 or _guarded_spelling(words[0]) != "*"))
    )


# A `$` in front of a quote is the shell's own quoting (`$'git'`), not a name.
_DOLLAR_QUOTE_RE = re.compile(r"\$(?=['\"])")


def _command_strings(word: str) -> Iterator[str]:
    """The command strings a word may hand to a shell: the word itself when it
    holds more than one word, the value after a long option's `=`, and every
    tail of a short-option cluster (`-qc'git diff ...'` is `-q -c '...'`).

    Yielded one at a time: a long cluster has as many tails as letters, each
    nearly as long as the word, and building them all up front was where a
    crafted word spent the hook's whole timeout before `_spend` was reached."""
    texts: list[str] = []
    if _COMMAND_STRING_RE.search(word):
        texts.append(word)
    if word.startswith("--") and "=" in word:
        texts.append(word.split("=", 1)[1])
    cluster = None if word.startswith("--") else re.match(r"-([A-Za-z0-9]+)", word)
    tails = (word[cut:] for cut in range(2, cluster.end() + 1)) if cluster else ()
    for text in itertools.chain(texts, tails):
        _spend()
        if text and _names_guarded(text):
            yield text


def _decide_after(text: str, cwd: Path, made: bool) -> str | None:
    """`decide` for a command string a program hands to a shell, which starts
    with whatever the commands before the program may have made (`made`)."""
    global _made_before
    outer, _made_before = _made_before, made
    try:
        return decide(text, cwd)
    finally:
        _made_before = outer


def _tokenises(text: str) -> bool:
    try:
        _tokenise(text)
    except ValueError:
        return False
    return True


def _readable(text: str) -> list[str]:
    """The texts to decide for a command string a program hands to a shell.

    `text` itself if it splits into words. Otherwise a lone apostrophe in a
    comment (`sh -c "git diff ... # it's"`) may be all that stops it, and the
    string must not be skipped for it (#501): the same without its comments
    and here-document bodies, each body by itself with its comments taken out,
    and after the lines up to its `<<` (the way `_decide_uncommented` reads
    them). Failing that, bash still runs the lines before the first one it
    cannot parse, so each line (without its comment) that splits on its own and
    the most leading lines that split together are read. Every reading only ever adds
    a refusal."""
    if _tokenises(text):
        return [text]
    texts: list[str] = []
    # A lone backslash at the very end is a word of its own to bash (`a \`
    # runs `a` with the argument `\`), so the text is also read without it.
    if (len(text) - len(text.rstrip("\\"))) % 2:
        texts.extend(_readable(text[:-1]))
    bodies: list[str] = []
    ends: list[int] = []
    stripped = _without_comments(text, bodies, ends)
    if _tokenises(stripped):
        texts.append(stripped)
        scripts = [(body, stripped[:end]) for body, end in zip(bodies, ends)]
        for body, before in scripts:
            _spend()
            inner: list[str] = []
            inner_ends: list[int] = []
            script = _without_comments(body, inner, inner_ends)
            scripts.extend(
                (t, f"{before}\n{script[:end]}") for t, end in zip(inner, inner_ends)
            )
            texts.append(script)
            if _tokenises(_decode_ansi_c(script)):
                texts.append(f"{before}\n{script}")
        return texts
    # Each line is read without its own comment: an apostrophe in one line's
    # comment must not stop that line, or the lines after it, from being read.
    raw_lines = text.split("\n")
    lines = [_without_comments(line) for line in raw_lines]
    longest = ""
    typed = ""  # the longest leading lines as typed
    uncommented = ""  # the longest leading lines with comments taken out
    for count, line in enumerate(lines):
        _spend()
        if _tokenises(line):
            texts.append(line)
        joined = "\n".join(lines[: count + 1])
        if _tokenises(joined):
            longest = joined
        # A quote opened on an earlier line carries its state over a later line
        # that starts with `#`: that line is quoted text, not a comment. So the
        # leading lines are also read as typed, and with comments taken out of
        # them as a whole.
        prefix = "\n".join(raw_lines[: count + 1])
        if _tokenises(prefix):
            typed = prefix
        prefix_uncommented = _without_comments(prefix)
        if _tokenises(prefix_uncommented):
            uncommented = prefix_uncommented
    if longest:
        texts.append(longest)
    texts.extend(w for w in (typed, uncommented) if w)
    return texts


def _check_unlisted_program(
    words: list[str], env: list[str], redirections: list[str], cwd: Path, made: bool
) -> None:
    """Refuse a program that would run a command refused on its own (#397).

    `words[0]` is not guarded and not a wrapper the guard knows. Each later
    word where a guarded command starts is checked from there to the end, with
    the assignments and redirections that reach it; each command string a word
    carries is checked as a command string of its own. Only the direction of
    over-refusing is guessed at: an option value that happens to read as a
    guarded command (`uname -- git diff --no-index a b`) is refused too.
    """

    # A substring, not a word: `-qcgit\ diff ...` is `-q -c 'git diff ...'`,
    # with no word boundary in front of the git. Looked for with the quoting
    # and braces the shell takes out removed too (`-qcg{,}it\ diff ...`).
    rest = " ".join(words[1:])
    plain = _SPELLING_RE.sub("", rest)
    if words[0] in _ARGUMENT_ONLY_PROGRAMS or not (
        "git" in plain or "pytest" in plain or "git" in rest or "pytest" in rest
        or _names_guarded(rest)
    ):
        return
    checked = 0
    for index in range(1, len(words)):
        _spend()
        inner = ""
        try:
            # A wrapper of either kind behind the program (`prlimit
            # --nofile=64 env -C /tmp git diff ...`, `sudo nsenter --wd=/tmp
            # git diff ...`) is checked from the wrapper on, or its options
            # would be skipped on the way to the git word behind them.
            if _starts_guarded(words[index:]) or (
                words[index].rpartition("/")[2] in _WRAPPERS | _OPAQUE_WRAPPERS
                and _names_guarded(" ".join(words[index:]))
            ):
                inner = " ".join(words[index:])
                checked += 1
                if checked > _MAX_UNLISTED_INNER:
                    raise Denied(
                        f"more than {_MAX_UNLISTED_INNER} guarded commands behind "
                        "one program, too many to check"
                    )
                start = index
                while start > 1 and _ASSIGNMENT_RE.match(words[start - 1]):
                    start -= 1
                _check_command(env + words[start:], cwd, redirections, made=made)
            for whole in _command_strings(words[index]):
                inner = whole
                for text in _readable(whole):
                    reason = _decide_after(text, cwd, made)
                    # The lexer leaves `$"git"` as the word `$git`; a shell runs git.
                    # (`$'git'` is decoded by `decide` itself, #406.)
                    dollar = _DOLLAR_QUOTE_RE.sub("", text)
                    if reason is None and dollar != text:
                        reason = _decide_after(dollar, cwd, made)
                    unsafe_env = [
                        a for a in env if _ASSIGNMENT_RE.match(a).group(1) not in SAFE_ENV
                    ]
                    if reason is None and (redirections or unsafe_env):
                        reason = (
                            "an assignment or redirection in front of the program "
                            "reaches the guarded command it runs, as it would in "
                            "front of the command itself"
                        )
                    if reason is not None:
                        raise Denied(reason)
        except Denied as exc:
            if len(inner) > 200:
                inner = inner[:200] + "..."
            raise Denied(
                f"`{words[0]}` runs `{inner}` as a command of its own, and that "
                f"command is refused on its own: {exc}. `{words[0]}` matches no "
                "allow rule, so Claude Code asks first in the default mode, but "
                "bypass and auto modes ask for nothing, so what it would run is "
                "checked as though it stood alone. Run the command as a command "
                "of its own."
            ) from None


def _check_command(
    words: list[str], cwd: Path, inherited: list[str] | None = None, *, made: bool
) -> None:
    # Redirections first: bash lets one stand in front of the command name, so
    # taking them out is what makes the word after them the verb rather than
    # the `>` being read as the verb and the command falling through unchecked.
    # `inherited` carries those of a program that runs this command (#397).
    _spend()
    words, redirections = _split_redirections(words)
    redirections += inherited or []

    # Leading VAR=value assignments, and zsh's `noglob` modifier among them.
    # A bare `noglob` takes no options and runs the next word as the command,
    # so that command is the one to check: `noglob echo git` is `echo git`, not
    # a wrapper hiding a guarded verb. zsh does not read an assignment after it
    # as one (`noglob FOO=1 cmd` looks for a command named `FOO=1`), but it is
    # read as one here anyway -- checked against the safe list, the only cost
    # is refusing a command zsh could not find.
    env: list[str] = []
    while words and (words[0] == "noglob" or _ASSIGNMENT_RE.match(words[0])):
        word = words.pop(0)
        if word != "noglob":
            env.append(word)
    if not words:
        return

    # `/usr/bin/git` and `./pytest` run the same tools their bare names do, so
    # the name is read with any directory taken off. The allow list matches the
    # bare spelling only, so a qualified one prompts rather than reaching a
    # rule -- it is read here because a guard that recognised one spelling and
    # not the other would be deciding by accident.
    name = words[0].rsplit("/", 1)[-1]

    # A wrapper the guard cannot see through, in front of something it guards.
    # A wrapper spelled with a `\` never gets this far: `decide` refuses it on
    # the string as typed, since an unquoted `\` is gone from `words` by now.
    if name in _WRAPPERS and (
        _names_guarded(" ".join(words)) or _guarded_spelling(_wrapped_word(words[1:])) == "*"
    ):
        raise Denied(
            f"`{words[0]}` runs another command and this guard does not model "
            f"its options, so it cannot tell what `{words[0]}` would run or "
            "what environment it would run under: `env GIT_EXTERNAL_DIFF=prog "
            "git diff HEAD~1 HEAD` puts the assignment where the guard reads "
            "the verb, and `env -S '...'` hides the whole invocation inside "
            "one word. Run the command as a command of its own."
        )

    # A wrapper the matcher does not step over, in front of something it
    # guards: refused whatever the wrapper's own arguments are (#395).
    # A name spelled with quotes, braces or a glob counts too (#404).
    rest = " ".join(words[1:])
    hidden = _OPAQUE_GUARDED_RE.search(rest)
    hidden = hidden.group(1) if hidden else None
    if name in _OPAQUE_WRAPPERS and hidden is None and _names_guarded(rest, _OPAQUE_GUARDED_RE):
        hidden = "a guarded command"
    if name in _OPAQUE_WRAPPERS and hidden:
        raise Denied(
            f"`{words[0]}` runs `{hidden}` where this guard cannot "
            "check it. flock, watch, taskset, chrt, "
            "unshare, ionice, find, systemd-run, bwrap, nsenter and "
            "flatpak-spawn match no allow rule, so Claude Code asks "
            "first in the default mode, but bypass and auto modes ask for "
            "nothing; and their own options can move the command out of this "
            "checkout (`unshare --wd`, `systemd-run`, `find -execdir`), hand it operands that "
            "are not in this string (`find -exec ... {}`) or pass it to `sh -c` "
            "as one string (`watch`, `flock -c`). Run the command as a command "
            "of its own."
        )

    # A name the shell builds into a guarded one (#404). A glob in a path,
    # `/usr/bin/g?t`, is read as the program it matches, so the rules below
    # apply to it as they would to `git`. Braces are refused: `{git,diff}
    # --no-index ...` is `git diff --no-index ...`, and the words they add are
    # not modelled here.
    spelled = None if name in ("git", "pytest") else _guarded_spelling(words[0])
    if spelled == "{":
        raise Denied(
            f"`{words[0]}` is a command name the shell expands with its braces "
            "before running it, and it can expand to `git` or `pytest`, which "
            "this guard checks only when the name is spelled out. Spell the "
            "name out"
        )
    if spelled == "*":
        raise Denied(
            f"`{words[0]}` is a wildcard the shell replaces with the names of "
            "files in the working directory, and the first of them becomes the "
            "command it runs: after `touch git`, `g?t diff ...` runs `git diff "
            "...`, with any other matching files as its first arguments. It can "
            "match `git` or `pytest`, which this guard checks only when the name "
            "is spelled out. Spell the name out"
        )
    if spelled is not None:
        words, name = [spelled, *words[1:]], spelled

    if _PYTHON_RE.match(name) and words[1:3] == ["-m", "pytest"]:
        verb, args = "pytest", words[3:]
    elif _PYTEST_NAME_RE.match(name):
        verb, args = "pytest", words[1:]
    elif name == "git":
        # `git --no-pager diff` and the like: the verb is the first word that
        # is not a global option or a global option's value. The value of
        # `-C dir` used to be read as the verb, so `git -C tests diff ...` was
        # never checked at all; bypass and auto modes prompt for nothing, so
        # the allow list matching only `git <verb>` is not the boundary (#470).
        start, cwd = _check_git_globals(words, env, cwd, made)
        if start >= len(words) or words[start] not in _GIT_VERBS:
            return
        verb, *args = words[start:]
    else:
        _check_unlisted_program(words, env, redirections, cwd, made)
        return

    if verb != "pytest":
        verb = f"git {verb}"

    # `env` first: an assignment's value is shell text like any other word, so
    # `FOO=$(...) pytest -q` substitutes before pytest starts. Scanning only
    # `words` left that one token to the left of everything the guard reads.
    for token in env + words:
        opaque = next((ch for ch in _OPAQUE if ch in token), None)
        if opaque is not None:
            raise Denied(
                f"`{verb}` with `{opaque}` in it: the guard cannot see what the "
                "shell would substitute or expand, so it cannot check the "
                "command that would actually run"
            )
        if token.startswith("-") and any(ch in token for ch in _GLOB):
            raise Denied(
                f"`{verb}` with a glob in an option (`{token}`): what it "
                "expands to depends on what is on disk, so the guard cannot "
                "see which option this is"
            )

    # Every guarded verb, not just pytest: `GIT_EXTERNAL_DIFF=prog git diff`
    # runs `prog` on each changed path, which is further than `--no-index` or
    # `--output` reach.
    for assignment in env:
        matched = _ASSIGNMENT_RE.match(assignment)
        name = matched.group(1) if matched else assignment.partition("=")[0]
        if name not in SAFE_ENV:
            raise Denied(
                f"`{name}=...` in front of `{verb}` changes what it loads or "
                "runs; the guard's safe list "
                f"(.claude/hooks/guard-bash.py) is {', '.join(sorted(SAFE_ENV))}"
            )

    if redirections:
        raise Denied(
            f"`{verb}` with a shell redirection (`{redirections[0]}`) reads or "
            "writes a file of the shell's choosing; the allow list never meant "
            "to grant that. bash accepts one in front of the command name as "
            "readily as after it, so `>out git diff HEAD` is the same command "
            "as `git diff HEAD >out`; a file-descriptor duplication (`2>&1`) "
            "names no path and is left alone"
        )

    if verb == "pytest":
        _check_pytest(args, cwd)
    else:
        _check_git(verb, args, cwd)


def _exports_a_name(words: list[str]) -> bool:
    """Whether this simple command is an export-family builtin naming a variable.

    `export` and `declare -p` on their own name nothing and are not this.

    A name with no `=` counts. `export GIT_EXTERNAL_DIFF` exports the name and
    a later command assigns to it, so
    `export GIT_EXTERNAL_DIFF; GIT_EXTERNAL_DIFF=prog; git diff HEAD` puts the
    program in git's environment exactly as the one-word spelling does, and
    asking only whether the builtin's own word carried an `=` answered no for
    it. Which name is dangerous is deliberately not modelled here: the reach
    is the same whatever it is called, and `SAFE_ENV` is where the names that
    change nothing are listed.
    """

    if not words or words[0] not in _EXPORT_BUILTINS:
        return False
    return any(not word.startswith("-") for word in words[1:])


def _turns_on_allexport(words: list[str]) -> bool:
    """Whether this simple command is the `set` that exports later assignments.

    `set -a` and `set -o allexport` put every variable assigned after them in
    the environment of every command bash then runs, so a plain
    `GIT_EXTERNAL_DIFF=prog` standing as its own command reaches the next git
    invocation without naming an export-family builtin at all. Only the arming
    spellings are read; `set +a` turns it back off and is not matched, which
    can leave the flag set for longer than bash would -- the over-refusing
    direction, and the safe one.
    """

    if not words or words[0] != "set":
        return False
    return any(
        word == "allexport"
        or (word.startswith("-") and not word.startswith("--") and "a" in word[1:])
        for word in words[1:]
    )


def _is_bare_assignment(words: list[str]) -> bool:
    """Whether this simple command is assignments and nothing else.

    For a name that is not in the environment, that sets a shell variable no
    child process sees; under `set -a` it sets an environment one, and
    `_turns_on_allexport` is what tells the two apart. A name that is already
    in the environment is another matter: see `_changes_the_environment`.
    """

    return bool(words) and all(_ASSIGNMENT_RE.match(word) for word in words)


def _changes_the_environment(words: list[str]) -> str | None:
    """The name a standalone assignment or `unset` changes for later commands.

    bash hands an exported variable's new value to every later command, and
    drops an unset one from their environment, with no export-family builtin
    in sight. `.claude/settings.json` exports `GIT_CONFIG_COUNT`, and the
    session exports `HOME` and `PATH`, so `GIT_CONFIG_COUNT=0; git log -p` and
    `unset GIT_CONFIG_COUNT; git log -p` switched off
    `safe.bareRepository=explicit`, and `HOME=planted; git log -p` read a
    `.gitconfig` a branch committed, each running a planted program (#465).

    The guard cannot tell which names the shell has exported, so an assignment
    to any name outside `SAFE_ENV` counts, as it does in front of the verb.
    Taking a name away matters only where the guard relies on it being there,
    which is the `GIT_CONFIG_*` settings env; `unset FOO` changes nothing git
    loads.
    """

    if _is_bare_assignment(words):
        names = [_ASSIGNMENT_RE.match(word).group(1) for word in words]
        return next((name for name in names if name not in SAFE_ENV), None)
    if words and words[0] == "unset":
        # `unset $n` may take GIT_CONFIG_COUNT away under another name (#543).
        if _split_mode == "joined" and any("$" in word for word in words[1:]):
            return _VARIABLE_NAME
        return next((word for word in words[1:] if word.startswith("GIT_CONFIG")), None)
    # A builtin, a loop or an arithmetic expression that assigns a name a
    # guarded command loads from (#470). Read against `_LOADED_NAMES`, not
    # `SAFE_ENV`, so `read -r line` and `let i=1` stay ordinary work.
    assigned = _assigned_by_builtin(words)
    # This change's own rules (#543) apply on the joined reading only, so the
    # plain reading stays main's and the two together only add refusals.
    if _split_mode == "joined":
        if any(word not in _NAME_MARKERS and _holds_variable(word) for word in assigned):
            return _VARIABLE_NAME
        if any(_INDIRECT_DEFAULT_RE.search(word) for word in words):
            return _VARIABLE_NAME
    assigned += [word for word, nxt in zip(words, words[1:]) if _ARITHMETIC_ASSIGN_RE.match(nxt)]
    return _loaded_name(assigned)


def _loaded_name(assigned: list[str]) -> str | None:
    """The first of these names a guarded command loads from, if any.

    A word is read up to its first character that cannot be in a name, so
    `HOME=x` and `PATH[0]` count as HOME and PATH.
    """
    for name in assigned:
        word = name
        if word in _NAME_MARKERS:
            # The variable-held name is this change's own rule, applied on the
            # joined reading only; the plain reading is main's (see `decide`).
            if word == _VARIABLE_NAME and _split_mode == "plain":
                continue
            return word
        name = re.match(r"[A-Za-z0-9_]*", word).group(0)
        if name in _LOADED_NAMES or name.startswith(_LOADED_PREFIXES):
            return name
        # A subscript is read as arithmetic when the name is assigned, so
        # `read 'a[HOME=1]'` and `wait -p 'a[HOME=1]'` assign HOME.
        if "[" in word:
            inner = _loaded_name(_arithmetic_names(word.partition("[")[2]))
            if inner:
                return inner
    return None


def _arithmetic_names(text: str) -> list[str]:
    """Every name in text read as an arithmetic expression, where bash may
    assign it (`HOME=7`, `a[HOME=1]`, `x=HOME=1`). A name behind `$` is
    expanded, not assigned, so it is left out, except `$_`, a positional
    parameter or `$@`/`$*`: bash evaluates the value they hold, which this
    guard cannot see (`: HOME=1; (( $_ ))` assigns HOME), so they yield
    `_UNKNOWN_EXPANSION`, which `_loaded_name` treats as a loaded name. A
    `$` expansion in an assigned position (`$n = 1`, `${n}ME++`) yields
    `_VARIABLE_NAME` the same way, since the name it spells is unknown.
    """
    names = re.findall(
        r"[A-Za-z_][A-Za-z0-9_]*",
        _EXPANSION_RE.sub(lambda match: f" {_expansion_arithmetic(match)} ", text),
    )
    if _SPECIAL_EXPANSION_RE.search(text):
        names.append(_UNKNOWN_EXPANSION)
    # Bash drops quotes in arithmetic: `(( "$n"ME = 1 ))` assigns like `$nME`.
    if _ASSIGNED_EXPANSION_RE.search(text.replace('"', "")):
        names.append(_VARIABLE_NAME)
    return names


def _descriptor_variable(words: list[str]) -> str | None:
    """The name a `{NAME}>file` redirection in these words assigns.

    `words` are a simple command's with its redirections still in them,
    because the word only names a variable when one follows it:
    `echo {HOME}` prints the word. `{fd}` stays ordinary work.
    """
    return _loaded_name(
        _arithmetic_names(
            " ".join(
                word
                for word, nxt in zip(words, words[1:])
                if _is_redirection(nxt) and _DESCRIPTOR_VARIABLE_RE.fullmatch(word)
            )
        )
    )


def _arithmetic_anywhere(command: str, tokens: list[str]) -> str | None:
    """A loaded name an arithmetic expression anywhere in the string assigns.

    These places bash reads arithmetic are found in the whole string rather
    than in one simple command, because none stays inside one:

    * a legacy `$[ ... ]` expansion is one word to bash however many `;`,
      `&&` or spaces it holds (`echo $[ 1 && 1,HOME=2 ]`), so every name after
      the first `$[` is read;
    * the two operands of a `[[ ]]` number comparison (`-eq`, `-lt`, ...) are
      the words either side of it, and an `&&` or `||` inside one `[[ ]]`
      splits it into two commands here (`[[ 0 -eq 1 || HOME=3 -eq 3 ]]`), so
      each comparison is read from the tokens wherever it is;
    * the operand of `-v` or `-R` in a `[[ ]]`, `[ ]` or `test` is read, since
      its subscript is arithmetic (`[[ -v a[HOME=1] ]]`);
    * everything after the first `${name:` offset or `${name[` subscript is
      read to the end of the string, so a nested `${ }` cannot end it early;
    * everything after the first `((` is read to the end of the string.

    Neither changes how the string is split into commands, so no command is
    hidden from the other checks. The name counts for every guarded command
    in the string, even one before it: the over-refusing direction. A loaded
    name in a later plain word is therefore reported too (`echo ${x:0}; git
    log -1 --grep=HOME`).
    """
    pairs = list(zip(tokens, tokens[1:]))
    operands = [left for left, right in pairs if right in _NUMBER_TESTS]
    operands += [right for left, right in pairs if left in _NUMBER_TESTS]
    # `[[ -v a[HOME=1] ]]` reads its subscript as arithmetic too.
    if any(token in ("[[", "[", "test") for token in tokens):
        operands += [right for left, right in pairs if left in ("-v", "-R")]
    # A substring offset or subscript inside `${ }` is arithmetic wherever it is.
    # Read to the end of the string from the first one, because a nested `${ }`
    # in an offset ends the `[^}]*` body early (`${x:${y-0},HOME=1}`).
    start = _ARITHMETIC_EXPANSION_START_RE.search(command)
    expansions = command[start.end() :] if start else ""
    # `(( ${y-HOME=1} ))` expands the default and then evaluates it, so the
    # text after the first `((` is arithmetic. Read to the end of the string,
    # as above, so a nested `))` cannot end it early.
    arithmetic_command = command.partition("((")[2]
    return _loaded_name(
        _arithmetic_names(
            " ".join(operands)
            + " "
            + command.partition("$[")[2]
            + " "
            + expansions
            + " "
            + arithmetic_command
        )
    )


def _command_words(words: list[str]) -> list[str]:
    """A simple command's words without its redirections and without the
    reserved words and prefixes that stand in front of its name (#470).

    `if true; then HOME=planted; git log -1; fi` splits into `then
    HOME=planted` among others, and the rules that read the first word saw
    `then` there and nothing to judge.
    """

    words, _ = _split_redirections(words)
    i = 0
    while i < len(words):
        # `function f { HOME=/tmp; }` defines f, and its body runs in this
        # shell when f is called, as `f() { HOME=/tmp; }` does; the header
        # hid the assignment behind it (#556).
        if words[i] == "function":
            i += 2
            continue
        if words[i] not in _LEADING_KEYWORDS:
            break
        i += 1
        # `command -p unset GIT_CONFIG_COUNT` runs `unset`: the options of
        # `command` (`-p`, `-v`, `-V`, `--`) stand between it and the name it
        # runs, and stepping over `command` alone left `-p` as the first word
        # (#472).
        if words[i - 1] == "command":
            while i < len(words) and words[i].startswith("-"):
                i += 1
    return words[i:]


def _makes_no_directory(words: list[str]) -> bool:
    """Whether these words (see `_command_words`) can make no directory entry
    a later `cd` of the same string could follow: a directory change, an
    `eval` (its own commands are read next), a bare assignment or `unset`
    (judged on their own by `_changes_the_environment`), or a plain git
    status, diff or log, `-C dir` in front or not, whose `--output` is refused
    on its own (#487).
    """
    if words[:2] == ["git", "-C"]:
        words = ["git", *words[3:]]
    return (
        not words
        or words[0] in _DIRECTORY_CHANGERS
        or words[0] in ("eval", "unset")
        or _is_bare_assignment(words)
        or (words[0] == "git" and "".join(words[1:2]) in _GIT_VERBS)
    )


def _directory_change(
    words: list[str], cwd: Path, cdpath: bool, made: bool
) -> Path | str | None:
    """Where a `cd` or `pushd` in these words moves the shell (#472).

    `words` are a simple command's (see `_command_words`). Returns None when
    they change no directory, the directory a change stays inside the checkout
    at, or the change as typed when it may leave the checkout. Anything that
    cannot be read as one literal path leaves: no operand (HOME), `-`
    (OLDPWD), an option, `+N`, a `~`, an expansion or a glob, an assignment in
    front, and every `popd`, which returns to a directory this string does not
    name. With CDPATH set or named in the string, bash searches it for a
    relative name that does not start with `./`, so such a name leaves too.
    A literal path is resolved, symlinks included, against `cwd`.

    `made` is set once an earlier command of the same string has run that may
    have made or replaced a directory entry (`ln -s / t && cd t`): the path is
    resolved from the disk as it is before the string runs, where `t` is not
    there yet, while bash follows the link `ln` has made by then. After one,
    only the project root, spelled as an absolute path, stays (#487).
    """
    shown = " ".join(words)
    assigned = False
    while words and _ASSIGNMENT_RE.match(words[0]):
        words, assigned = words[1:], True
    if not words or words[0] not in _DIRECTORY_CHANGERS:
        return None
    if assigned or words[0] == "popd" or len(words) != 2:
        return shown
    target = words[1]
    if (
        not target
        or target.startswith(("-", "+", "~"))
        or any(ch in target for ch in (*_OPAQUE, *_GLOB))
        or (cdpath and not target.startswith(("/", "./")))
        or _is_outside_repo(target, cwd)
        or (made and not _is_project_root(target))
    ):
        return shown
    return (cwd / target).resolve()


def _assigned_by_builtin(words: list[str]) -> list[str]:
    """The names a builtin or loop header in these words assigns (#470).

    `read` and `mapfile` assign their operands, `printf -v NAME` and
    `getopts optstring NAME` the word named, `for NAME in` and `select NAME
    in` the loop variable, `wait -p NAME` the name after `-p`, and `let` and
    `local` every name in their operands, read as
    assigned whether or not it is: over-refusing is the safe direction. An
    assignment in front of the builtin (`IFS= read -r HOME`) is stepped over.
    `wait` is the one exception: its plain operands are job ids (`wait $pid`)
    and assign nothing, so only `-p NAME` counts.
    """

    while words and _ASSIGNMENT_RE.match(words[0]):
        words = words[1:]
    if not words:
        return []
    name, args = words[0], words[1:]
    if name in _NAMED_OPERAND:
        # `getopts -- ab PATH` is `getopts ab PATH`: `--` ends its options
        # and is not the option string, so the name sits one word later.
        if name == "getopts" and args[:1] == ["--"]:
            args = args[1:]
        return [next(iter(args[_NAMED_OPERAND[name] :]), "")]
    if name == "let":
        # Every literal name, and a `$n` in an assigned position (#543).
        text = " ".join(args)
        names = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text)
        if _ASSIGNED_EXPANSION_RE.search(text.replace('"', "")):
            names.append(_VARIABLE_NAME)
        return names
    if name == "local":
        # `local NAME=value` assigns NAME in a function and every command it
        # runs, and `local -i NAME=expr` reads expr as arithmetic, so every
        # name in the operands counts, read as assigned as `let` reads them.
        # A name operand that holds a `$` (`local $n`, `local ${n}ME=x`) and
        # a `local -n` whose target holds one make an unknown name (#543).
        names = _arithmetic_names(" ".join(args))
        nameref = any(
            word.startswith("-") and not word.startswith("--") and "n" in word
            for word in args
        )
        if any(
            _holds_variable(word) or (nameref and "$" in word)
            for word in args
            if not word.startswith("-")
        ):
            names.append(_VARIABLE_NAME)
        return names
    if name == "printf":
        # `-v NAME` or `-vNAME`; printf takes no other option.
        option = "".join(args[:1])
        return [option[2:] or "".join(args[1:2])] if option.startswith("-v") else []
    valued = _ASSIGNING_BUILTINS.get(name)
    if valued is None:
        return []
    names: list[str] = []
    remaining = iter(args)
    for word in remaining:
        if not word.startswith("-"):
            # `wait` operands are job ids (`wait $pid`); only `-p` names one.
            if name != "wait":
                names.append(word)
            continue
        # Letters are options until the first that takes a value, which is
        # the rest of the word or, when nothing is attached, the next word.
        for k, letter in enumerate(word[1:], start=2):
            if letter in valued:
                value = word[k:] or next(remaining, "")
                if letter == _NAMING_OPTION.get(name, "a"):
                    names.append(value)
                break
    return names


# ------------------------------------------- redirections on a group or call

# A redirection written after a compound command applies to every command in
# it, and one written on the call of a shell function applies to every
# command its body runs: `{ git diff HEAD; } >.env` and
# `f() { git diff HEAD; }; f >.env` truncate .env before git starts, as
# `git diff HEAD >.env` does. The simple-command reading charges neither to
# git, because the redirection stands in a command of its own (`} >.env`,
# `f >.env`). Nor does it charge an `exec` that runs no command, which
# redirects the shell itself for every later command: `exec <.env; git log
# --stdin` prints the first line of .env (#556). See `_check_redirected_groups`.
_GROUP_CLOSERS = frozenset({"}", "fi", "done", "esac"})

# An operator token cut into its `(` and `)`, keeping `<(` and `>(` whole:
# `)>` is `)` then `>`, and `f()` defines a function.
_PAREN_SPLIT_RE = re.compile(r"[<>]\(|[()]|(?:[^()<>]|[<>](?!\())+")


def _separates(token: str) -> bool:
    """Whether a token ends a simple command: an operator that is not a
    redirection. A `(` or `)` does; a `<(` does not."""
    return _is_operator(token) and not _is_redirection(token)


def _file_redirections(words: list[str]) -> list[str]:
    """The redirections in these words that open a file: not a descriptor
    duplication (`2>&1`), and not /dev/null, which holds nothing to read and
    keeps nothing written."""
    _, found = _split_redirections(words)
    return [r for r in found if re.sub(r"^[0-9]*[<>&|]+", "", r) != "/dev/null"]


def _group_tokens(text: str, trapped: list[str] | None = None) -> list[str]:
    """The tokens of `text`, with each `(` and `)` a token of its own, and
    the text of each `eval`, and the command of each `trap`, read in place.

    Both run that text in this shell, so it is read as a brace group, and a
    redirection written on the `eval` is written after the group:
    `eval 'true; f' >.env` reads as `{ true; f; } <>.env`, each file it
    opens carried by a `<`. A text that does not tokenise is left as it was.
    Raises ValueError when `text` itself does not. The commands of each `trap`
    are added to `trapped` too, when it is given.
    """
    tokens: list[str] = []
    for token in _tokenise(text):
        _spend()
        tokens += _PAREN_SPLIT_RE.findall(token) if _is_operator(token) else [token]
    out: list[str] = []
    i = 0
    while i < len(tokens):
        _spend()
        word = tokens[i]
        i += 1
        if word not in ("eval", "trap"):
            out.append(word)
            continue
        end = next((k for k in range(i, len(tokens)) if _separates(tokens[k])), len(tokens))
        args, _ = _split_redirections(tokens[i:end])
        written = _file_redirections(tokens[i:end])
        if word == "eval":
            text = " ".join(itertools.dropwhile(lambda w: w == "--", args))
        else:
            # `trap [--] COMMAND SIGNAL...`: the command is the first operand.
            text = next(itertools.dropwhile(lambda w: w.startswith("-"), args), "")
        try:
            inner = _group_tokens(text, trapped)
        except ValueError:
            out.append(word)
            continue
        if word == "trap" and trapped is not None:
            trapped += [*inner, ";"]
        out += ["{", *inner, ";", "}", *(part for r in written for part in ("<", r))]
        i = end
    return out


_LOOP_OPENERS = frozenset({"while", "until", "for", "select"})

# Words after which a command, or a reserved word such as `for` or `{`, may
# still start. bash takes both `-p` and `--` after `time`.
_BEFORE_A_COMMAND = _LEADING_KEYWORDS | {"time", "-p", "--", "coproc", "function"}

# Those that may take a name first: `function g {`, `coproc W {`.
_BEFORE_A_NAME = frozenset({"coproc", "function"})


def _still_leading(token: str, before: str, leading: bool) -> bool:
    """Whether a command may start after `token`. `before` is the token in
    front of it, and `leading` whether a command could start at `token`."""
    # `then` and `do` need no `;` after `]]` or a group closer:
    # `if { true; } then`.
    return (
        _separates(token)
        or token == "]]"
        or (
            leading
            and (
                token in _BEFORE_A_COMMAND
                or token in _GROUP_CLOSERS
                or before in _BEFORE_A_NAME
            )
        )
    )


def _is_case_label(tokens: list[str], index: int) -> bool:
    """Whether the word at `index` reads as the label of a `case` branch:
    `done)` or `done|x)`."""
    end = index + 1
    while tokens[end : end + 1] == ["|"]:
        _spend()
        end += 2
    return any(token.startswith(")") for token in tokens[end : end + 1])


def _loops_twice(tokens: list[str]) -> list[str]:
    """`tokens` with each outermost loop written twice, since a change made in
    a loop's body reaches the commands before it on the next pass:
    `for i in 1 2; do git diff HEAD; export GIT_EXTERNAL_DIFF=prog; done`.
    """
    out: list[str] = []
    opened: list[int] = []
    leading = True
    before = ""
    for index, token in enumerate(tokens):
        _spend()
        if leading and token in _LOOP_OPENERS:
            opened.append(len(out))
        out.append(token)
        # A closer is read only after a separator, or after a closer that
        # follows one: `fi done`. `leading` also covers the word after `coproc`,
        # which the tokeniser gives without its quotes: `coproc echo 'done'`
        # ends no loop. Nor does a `case` label in the loop: `done) true;;`.
        if token == "done" and opened and _separates(before):
            if "case" in out[opened[-1] :] and _is_case_label(tokens, index):
                continue
            start = opened.pop()
            if not opened:
                out += [";", *out[start:]]
        # A reserved word is one only where a command starts.
        leading = _still_leading(token, before, leading)
        if token not in _GROUP_CLOSERS:
            before = token
    # A loop whose end was not found, such as `for i in 1 2; { ...; }`, is read
    # as running to the end.
    if opened:
        out += [";", *out[opened[0] :]]
    return out


def _function_bodies(tokens: list[str]) -> tuple[set[str], list[str]]:
    """The names of the functions defined in these words (`_group_tokens`),
    and the words of their bodies, each followed by a `;`."""
    names: set[str] = set()
    bodies: list[str] = []
    for index, token in enumerate(tokens):
        _spend()
        if tokens[index + 1 : index + 3] == ["(", ")"]:
            names.add(token)
            start = index + 3
        # `function f ()` is read at its name, by the test above.
        elif token == "function" and tokens[index + 2 : index + 4] != ["(", ")"]:
            names.update(tokens[index + 1 : index + 2])
            start = index + 2
        else:
            continue
        closers: list[str] = []
        leading = True
        before = ""
        for word in tokens[start:]:
            _spend()
            bodies.append(word)
            if word in _CLOSED_BY and (leading or "(" in word):
                closers.append(_CLOSED_BY[word])
            # As in `_loops_twice`: `coproc echo '}'` closes no group.
            elif closers[-1:] == [word] and (word == ")" or _separates(before)):
                closers.pop()
                if not closers:
                    break
            leading = _still_leading(word, before, leading)
            if word not in _GROUP_CLOSERS:
                before = word
        bodies.append(";")
    return names, bodies


# What a string that defines a function or sets a trap has in it.
_RUN_LATER_RE = re.compile(r"\bfunction\b|\btrap\b|\(\s*\)")


def _run_later(command: str) -> tuple[set[str], list[str]]:
    """The functions `command` defines, and the words bash runs later than
    they are written: each function's body and each `trap` text.

    Where a function is called is not worked out, so its body counts as run at
    the end of the string, after every change made there, the over-refusing
    reading. A `trap` text may make a change and then call a function, and may
    run more than once, so each is read before the bodies and again after them.
    Nothing is returned when none of them names a guarded command.
    """
    # A string that holds neither is not read a second time (#410).
    if not _RUN_LATER_RE.search(command):
        return set(), []
    trapped: list[str] = []
    names, bodies = _function_bodies(_group_tokens(command, trapped))
    later = trapped + bodies + trapped
    return (names, later) if _names_guarded(" ".join(later)) else (set(), [])


def _sets_for_a_call(words: list[str], functions: set[str]) -> bool:
    """Whether a simple command puts a setting in front of the call of a
    function: `GIT_EXTERNAL_DIFF=prog f` hands it to every command in f. A
    name with a `$` in it may be a function's.

    A setting in front of a special builtin counts too (#578), as one that
    stays set: `trap 'git diff HEAD' EXIT; GIT_EXTERNAL_DIFF=prog exit` runs
    prog. Whether POSIX mode is on is not worked out, so `X=1 :` counts without
    it, the over-refusing reading."""
    # `time -p X=1 f` times the call with the setting in place.
    # So does `time -- X=1 f` or `coproc X=1 f`, and `X=1 command eval f` calls
    # f through the words in front of the name.
    words = list(itertools.dropwhile(lambda word: word in _BEFORE_A_COMMAND, words))
    settings = list(itertools.takewhile(_ASSIGNMENT_RE.match, words))
    name = "".join(_command_words(words[len(settings) :])[:1])
    called = name in functions or (bool(functions) and "$" in name)
    return (called or name in _SPECIAL_BUILTINS) and any(
        _ASSIGNMENT_RE.match(word).group(1) not in SAFE_ENV for word in settings
    )


def _check_redirected_groups(command: str) -> None:
    """Refuse a redirection that reaches a guarded command from outside its
    simple command (#556): one written after a group (`}`, `)`, `fi`,
    `done`, `esac`, so `coproc { ...; }` too) or on the call of a function
    defined in the string, when a guarded command is named before it, and one
    on an `exec` that runs no command, in a string that names one anywhere.
    `eval` and `trap` texts are read in place (`_group_tokens`).

    What the group holds, or the function's body, is not worked out: every
    word before the redirection counts, the over-refusing reading.
    """
    # Every refusal below needs a file redirection, and a redirection is
    # written with a `<` or a `>`. A string with neither is left alone before
    # it is read a second time: a 330 KB path glob already used most of the
    # budget in the pass above (#410).
    if "<" not in command and ">" not in command:
        return
    if not _names_guarded(command):
        return
    try:
        tokens = _group_tokens(command)
    except ValueError:
        return
    functions = {name for word, name in zip(tokens, tokens[1:]) if word == "function"}
    functions |= {
        name
        for name, opening, closing in zip(tokens, tokens[1:], tokens[2:])
        if (opening, closing) == ("(", ")")
    }
    commands: list[list[str]] = [[]]
    for token in tokens:
        if _separates(token):
            commands.append([])
        else:
            commands[-1].append(token)
    # A loop body runs again, so a function defined after the call exists on
    # the next pass: for a command inside a loop, the text up to the
    # outermost loop's `done` counts as well as the text before it.
    loop_end: dict[int, int] = {}
    opened: list[int] = []
    for index, words in enumerate(commands):
        _spend()
        lead = words[1:] if words[:1] in (["do"], ["then"], ["else"], ["{"]) else words
        if lead[:1] and lead[0] in _LOOP_OPENERS:
            opened.append(index)
        elif lead[:1] == ["done"] and opened:
            start = opened.pop()
            if not opened:
                for k in range(start, index + 1):
                    loop_end[k] = index
    before = ""
    for index, words in enumerate(commands):
        _spend()
        written = _file_redirections(words)
        head = _command_words(words)
        # `time f >.env`, `time -p f >.env`, `X=1 f >.env` and
        # `X=1 time f >.env` redirect f: read past the assignments and `time`
        # words, in any order. An assignment-only command keeps its head.
        while True:
            if head[:1] == ["time"]:
                head = head[1:]
                while head[:1] and head[0] in ("-p", "--"):
                    head = head[1:]
            elif len(head) > 1 and _ASSIGNMENT_RE.match(head[0]):
                head = head[1:]
            else:
                break
        # With a function defined, a head word with a `$` in it (`$g`, `${g}`,
        # `"$g"`, `"$@"`) may name it: `g=f; $g >.env` runs f with the
        # redirection. Read as a call, the over-refusing reading.
        expands = bool(functions) and bool(head) and "$" in head[0]
        if not written:
            pass
        elif not head or head[0] in _GROUP_CLOSERS or head[0] in functions or expands:
            later = (
                " ".join(" ".join(w) for w in commands[index + 1 : loop_end[index] + 1])
                if index in loop_end
                else ""
            )
            if _names_guarded(before) or _names_guarded(later):
                raise Denied(
                    f"`{written[0]}` written after a group, or on the call of "
                    "a function, applies to every command the group or the "
                    "function's body runs, and a guarded command comes before "
                    "it: `{ git diff HEAD; } >.env` and `f() { git diff HEAD; "
                    "}; f >.env` truncate .env before git starts, as `git diff "
                    "HEAD >.env` does, and so does one on an `eval` of such a "
                    "text. Run the guarded command without the redirection"
                )
        elif head[0] == "exec" and all(
            _DESCRIPTOR_VARIABLE_RE.fullmatch(word)
            for word in _exec_operands(head[1:])
        ):
            raise Denied(
                f"`exec {written[0]}` runs no command, so it redirects this "
                "shell for every command after it, and a guarded command in "
                "this string inherits the file: `exec <.env; git log --stdin` "
                "prints the first line of .env. Run the guarded command "
                "without it"
            )
        before += " " + " ".join(words)


# The shells that run their standard input when nothing else names a program.
_STDIN_SHELLS = frozenset({"sh", "bash", "dash", "ash", "ksh", "zsh"})

# One of those, by the end of its name, or standard input named as a file,
# anywhere in a string.
_SHELL_WORD_RE = re.compile(r"sh\b|/stdin\b|/fd/0\b")

# Such a shell and its arguments, joined by single spaces, when it runs its
# standard input: options only (`-o`, `-O`, `--rcfile` and `--init-file` take a
# value), or `-s`, or standard input named as the script. `-c` or a script file
# is its program otherwise, and standard input is only data.
_STDIN_SHELL_RE = re.compile(
    r"\S+"
    r"(?: --(?:rcfile|init-file) \S+"
    r"| --(?!(?:rcfile|init-file) )[\w-]+"
    r"| [-+][^\soOcs-]*[oO] \S+"
    r"| [-+][^\soOcs-]+)*"
    r"(?: -(?!-)(?=[^\sc]*s)[^\sc]+(?: .*)?"
    r"|(?: --?)?(?: (?:/dev/stdin|/dev/fd/0|/proc/self/fd/0)(?: .*)?)?)"
)

# `source` and `.` run standard input in this shell when it is the file named.
_STDIN_SOURCE_RE = re.compile(
    r"(?:source|\.)(?: --)? (?:/dev/stdin|/dev/fd/0|/proc/self/fd/0)(?: .*)?"
)

# Programs for which a shell's name is only a word: `grep bash`,
# `gh pr create --label bash`, `shellcheck -s bash -`.
_SHELL_NAME_IS_TEXT = _ARGUMENT_ONLY_PROGRAMS | {"gh", "git", "shellcheck"}

_PRINTERS = frozenset({"echo", "printf"})
_ECHO_FLAGS_RE = re.compile(r"-[neE]+")
_CONVERSION_RE = re.compile(r"%(?:%|[-+ #0]*(?:[1-9][0-9]*)?(?:\.[0-9]*)?[A-Za-z])")

# The most text a `printf` may print by repeating its format. A short command
# can print more than fits in memory, and a hook that dies lets the command run.
_MAX_PRINTED = 65536

# What opens a group of commands, and the token that closes it.
_CLOSED_BY = {
    "(": ")",
    "<(": ")",
    ">(": ")",
    "{": "}",
    "if": "fi",
    "while": "done",
    "until": "done",
    "for": "done",
    "select": "done",
    "case": "esac",
}
_PIPES = frozenset({"|", "|&"})


def _pipelines(command: str) -> Iterator[list[list[str]]]:
    """The simple commands of each outermost pipeline of `command`.

    A group belongs to the pipeline it stands in, with every command inside
    it: `{ echo a; echo b; } | sh` is one pipeline. Which command of a group
    writes to which is not worked out, the over-refusing reading.
    """
    closers: list[str] = []
    words: list[str] = []
    commands = [words]
    last = ""
    for token in _group_tokens(command):
        _spend()
        # bash reads on past a newline after a `|`.
        if last in _PIPES and not token.strip("\n"):
            continue
        last = token.strip("\n")
        # A reserved word is one only where a command starts.
        leading = all(word in _BEFORE_A_COMMAND for word in words)
        if token in _CLOSED_BY and (leading or "(" in token):
            closers.append(_CLOSED_BY[token])
        elif closers[-1:] == [token] and (leading or token == ")"):
            closers.pop()
        elif not _separates(token):
            words.append(token)
            continue
        elif not closers and last not in _PIPES:
            yield commands
            commands = []
        words = []
        commands.append(words)
    yield commands


def _stdin_shells(words: list[str]) -> Iterator[list[str]]:
    """For each shell in a simple command that runs its standard input, the
    words up to its name: a program in front may start it (`sudo bash`)."""
    if next(iter(words), "") in _SHELL_NAME_IS_TEXT:
        return
    # `time -p source /dev/stdin` and `X=1 source /dev/stdin` run it too.
    named = list(
        itertools.dropwhile(
            lambda word: _ASSIGNMENT_RE.match(word) or word in _BEFORE_A_COMMAND, words
        )
    )
    if _STDIN_SOURCE_RE.fullmatch(" ".join(named)):
        yield ["bash"]
    for index, word in enumerate(words):
        _spend()
        if os.path.basename(word) in _STDIN_SHELLS and _STDIN_SHELL_RE.fullmatch(
            " ".join(re.sub(r"\s", "_", each) for each in words[index:])
        ):
            yield [*words[:index], word]


def _unescape(text: str) -> str:
    """`text` with the backslash escapes `printf` and `echo -e` decode."""
    return _ANSI_C_ESCAPE_RE.sub(_ansi_c_escape, text)


def _printed(words: list[str]) -> str:
    """The text an `echo` or `printf` in a simple command prints, or `""`.

    `printf` prints its format with each conversion replaced by the next
    argument, and starts the format again while arguments are left.
    """
    found = list(
        itertools.dropwhile(lambda word: os.path.basename(word) not in _PRINTERS, words)
    )
    if not found:
        return ""
    name, *args = found
    if os.path.basename(name) == "echo":
        flags = list(itertools.takewhile(_ECHO_FLAGS_RE.fullmatch, args))
        text = " ".join(args[len(flags) :])
        return (_unescape(text) if "e" in "".join(flags) else text) + "\n"
    template, *rest = list(itertools.dropwhile(lambda arg: arg == "--", args)) or [""]
    template = _unescape(template)
    values = deque(rest)

    def convert(match: re.Match[str]) -> str:
        if match.group() == "%%":
            return "%"
        value = values.popleft() if values else ""
        return _unescape(value) if match.group().endswith("b") else value

    printed = ""
    while True:
        _spend()
        left = len(values)
        printed += _CONVERSION_RE.sub(convert, template)
        if not values or len(values) == left:
            return printed
        if len(printed) > _MAX_PRINTED:
            raise Denied(
                f"a `printf` in this command prints more than {_MAX_PRINTED} "
                "characters by repeating its format, too much to check as text "
                "a shell may run"
            )


def _check_fed_shells(command: str, directories: list[Path], moved: str | None) -> None:
    """Refuse text fed to a shell as its program when it would be refused as
    that shell's `-c` string (#565): what an `echo` or `printf` in the shell's
    pipeline prints, and each here-string there.

    `directories` are those the shell may be in. `moved` is a change made
    somewhere in the string that a guarded command must not run after: the
    loop in `_decide` sees `cd /tmp` in `echo '...' | (cd /tmp; bash)`, but no
    guarded name in the `bash` after it.
    """
    if not _SHELL_WORD_RE.search(_SPELLING_RE.sub("", command)):
        return
    made = _made_before
    for commands in _pipelines(command):
        plain = [_command_words(words) for words in commands]
        texts = [_printed(words) for words in plain]
        for words in commands:
            _, redirections = _split_redirections(words)
            parts = (redirection.partition("<<<") for redirection in redirections)
            texts += [f"{text}\n" for _, operator, text in parts if operator]
        shells = [shell for words in plain for shell in _stdin_shells(words)]
        # Each text, and all of them as the one script they make together.
        for shell, text in itertools.product(shells, [*texts, "".join(texts)]):
            _spend()
            if not _names_guarded(text):
                continue
            if moved:
                raise Denied(
                    f"text fed to a shell names a guarded command, and `{moved}` in "
                    "the same string may change the directory or environment that "
                    "shell starts in. Run the command on its own"
                )
            try:
                for directory in directories:
                    _check_command([*shell, "-c", text], directory, made=made)
            except Denied as exc:
                raise Denied(
                    "text fed to a shell on its standard input runs as though it "
                    f"were typed, so it is checked as a `-c` string is: {exc}"
                ) from None
        made = made or not all(map(_makes_no_directory, plain))


def _exec_operands(words: list[str]) -> list[str]:
    """The words of an `exec` after its options.

    `exec -c`, `-l`, `-a NAME` (alone or bundled, `-cla NAME`) and `--` only
    shape the command `exec` would run, so `exec -- <.env` and
    `exec -a x <.env` run no command either.
    """
    rest = list(words)
    while rest:
        word = rest[0]
        if word == "--":
            return rest[1:]
        if len(word) > 1 and word[0] == "-" and all(c in "cla" for c in word[1:]):
            rest.pop(0)
            if word.endswith("a") and rest:
                rest.pop(0)
            continue
        break
    return rest


# The characters that open an extglob group when an unquoted `(` touches them.
# With `shopt -s extglob` on, `@(...)`, `?(...)`, `*(...)`, `+(...)` and
# `!(...)` are part of the word they touch and match files the way `*` does,
# and Claude Code runs a call one line at a time, so a first line
# `shopt -s extglob` turns them on for the next. The lexer here ends a word at
# the `(`, so `/usr/bin/g@(i)t diff /dev/null ./.env` reached the checks as
# `/usr/bin/g@`, a subshell and a command named `t`, none of them git, and bash
# printed `.env`. See `_extglob_flattened`.
_EXTGLOB_OPENERS = frozenset("@?*+!")


def _mask_quotes(command: str) -> str:
    """The command with every quoted or escaped character replaced by `Q`.

    The copy is the same length as the command, so an index into one is an
    index into the other. `$'...'` is masked as a quote in which a backslash
    escapes the next character, as bash reads it.
    """
    masked: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            masked.append("Q")
            if ch == "\\" and quote != "'" and i + 1 < len(command):
                i += 1
                masked.append("Q")
            elif ch == quote[-1]:
                quote = ""
        elif ch == "\\":
            masked.append("Q")
            if i + 1 < len(command):
                i += 1
                masked.append("Q")
        elif ch == "$" and command[i + 1 : i + 2] == "'":
            masked.append("QQ")
            i += 1
            quote = "$'"
        elif ch in "'\"":
            masked.append("Q")
            quote = ch
        else:
            masked.append(ch)
        i += 1
    return "".join(masked)


def _extglob_flattened(command: str) -> tuple[str, str] | None:
    """The command with each unquoted extglob group written as `*`, and the
    first group as typed, or None when it has none.

    Read as `/usr/bin/g*t`, the name in `_EXTGLOB_OPENERS`' example is the
    path glob the checks already read as git. A group can only match what `*`
    matches, so the reading can only refuse more: `ls @(README|AGENTS).md`
    reads as `ls *.md` and still passes. A group runs to its matching `)` in
    the quote-masked command, so a quoted `'@'(x)` or `@'('` is no group, and
    an opener with no matching `)` is left as typed. The `*` a group is
    written as opens the next one when a `(` touches it (`g@(i)(t)` is `g*`),
    as bash reads `*(t)`. A backslash-newline is taken out first, as bash
    takes it out before it reads a word.
    """
    command = command.replace("\\\n", "")
    masked = _mask_quotes(command)
    closing: dict[int, int] = {}
    opened: list[int] = []
    for index, ch in enumerate(masked):
        _spend()
        if ch == "(":
            opened.append(index)
        elif ch == ")" and opened:
            closing[opened.pop()] = index
    out: list[str] = []
    unquoted_opener = False
    first = None
    index = 0
    while index < len(command):
        _spend()
        if masked[index] == "(" and unquoted_opener and index in closing:
            close = closing[index]
            first = first or command[index - 1 : close + 1]
            out[-1] = "*"
            index = close + 1
            continue
        out.append(command[index])
        unquoted_opener = masked[index] in _EXTGLOB_OPENERS
        index += 1
    if first is None:
        return None
    return "".join(out), first


def _decide_extglob(command: str, cwd: str | os.PathLike[str] | None) -> str | None:
    """`_decide`, then the same with each extglob group written as `*`.

    The second reading only ever adds a refusal; a command refused as typed
    keeps the reason it gets as typed.
    """
    reason = _decide(command, cwd)
    if reason is not None:
        return reason
    flattened = _extglob_flattened(command)
    if flattened is None:
        return None
    rewritten, group = flattened
    reason = _decide(rewritten, cwd)
    if reason is None:
        return None
    if len(group) > 40:
        group = group[:37] + "..."
    return (
        f"`{group}` is an extglob pattern: with `shopt -s extglob` on, bash "
        "reads it as part of the word it touches and matches the word against "
        "files the way `*` does, and the command is refused once the pattern "
        f"is read as `*`: {reason}"
    )


def _decide_joined(command: str, cwd: str | os.PathLike[str] | None) -> str | None:
    """`_decide_extglob`, then the same with every backslash-newline taken out.

    bash drops a backslash-newline before it reads a word, so `gi\\<newline>t`
    is `git`, outside quotes and inside double quotes alike. Single quotes keep
    the pair, but a shell handed the string (`bash -c 'gi\\<newline>t ...'`)
    drops it in turn. Reading as typed, the guard saw two words `gi` and `t`
    and let `git diff --no-index /dev/null ./.env` run. The second reading only
    ever adds a refusal; a command refused as typed keeps that reason.
    """
    reason = _decide_extglob(command, cwd)
    if reason is not None or "\\\n" not in command:
        return reason
    reason = _decide_extglob(command.replace("\\\n", ""), cwd)
    if reason is None:
        return None
    return (
        "a backslash-newline is taken out by the shell before it reads a word, "
        "here or in the shell a command string is handed to, and the command "
        f"is refused once it is read that way: {reason}"
    )


def _here_delimiter(command: str, start: int) -> tuple[str, bool, int]:
    """The here-document delimiter written from `start`, just past a `<<`:
    the word with its quoting taken out, whether `<<-` strips leading tabs
    from the lines, and where the word ends."""
    i = start
    tabs = command[i : i + 1] == "-"
    i += tabs
    while command[i : i + 1] in (" ", "\t"):
        i += 1
    word: list[str] = []
    quote = ""
    while i < len(command):
        _spend()
        ch = command[i]
        if quote:
            if ch == quote:
                quote = ""
            else:
                word.append(ch)
        elif ch in "'\"":
            quote = ch
        elif ch == "\\":
            word.append(command[i + 1 : i + 2])
            i += 1
        elif ch in " \t" or ch in _PUNCTUATION:
            break
        else:
            word.append(ch)
        i += 1
    return "".join(word), tabs, i


def _here_bodies_end(
    command: str,
    start: int,
    pending: list[tuple[str, bool]],
    bodies: list[str] | None = None,
) -> int:
    """Where the here-document bodies that begin at `start` end, each added to
    `bodies` without its delimiter line, and with the leading tabs `<<-`
    strips taken off. One whose delimiter line never comes is not skipped: a
    `<<` that is a shift (`$((1<<2))`) must not swallow the rest of the
    string."""
    for delimiter, tabs in pending:
        i = start
        while i < len(command):
            _spend()
            end = command.find("\n", i)
            end = len(command) if end < 0 else end
            line = command[i:end]
            i = end + 1
            if (line.lstrip("\t") if tabs else line) == delimiter:
                if bodies is not None:
                    body = command[start : end - len(line)]
                    if tabs:
                        body = "\n".join(part.lstrip("\t") for part in body.split("\n"))
                    bodies.append(body)
                start = i
                break
    return start


def _without_comments(
    command: str, bodies: list[str] | None = None, ends: list[int] | None = None
) -> str:
    """`command` without what bash never reads as words: each comment, a `#`
    that starts a word outside quotes, up to its newline, and the body of each
    here-document. A quote left open in either one pairs with a later quote
    when the string is lexed as typed, and the lines between become part of
    one word: `git status # it's`, a `git diff --no-index` line and `# it's`
    reached the checks as one `git status` (#487). Each body taken out is
    added to `bodies`, and to `ends` how much of the returned string runs up
    to the end of the line holding its `<<`."""
    out: list[str] = []
    pending: list[tuple[str, bool]] = []
    quote = ""
    word_start = True
    length = 0  # of the string in `out`
    i = 0
    while i < len(command):
        _spend()
        ch = command[i]
        end = i + 1
        if quote:
            if ch == "\\" and quote == '"':
                end += 1
            elif ch == quote:
                quote = ""
        elif ch == "#" and word_start:
            newline = command.find("\n", i)
            i = len(command) if newline == -1 else newline
            continue
        elif ch == "\\":
            end += 1
            # A backslash-newline is gone before bash reads the word around it.
            if command[i + 1 : end] != "\n":
                word_start = False
        elif command.startswith("$$", i):
            end = i + 2  # the shell's PID: its `$` opens no `$'...'`
            word_start = False
        elif command.startswith("$'", i):
            end = _ansi_c_end(command, i + 2) + 1
            word_start = False
        elif command.startswith("<<<", i):
            end = i + 3
            word_start = True
        elif command.startswith("<<", i):
            delimiter, tabs, end = _here_delimiter(command, i + 2)
            if delimiter:
                pending.append((delimiter, tabs))
        elif ch == "\n":
            found: list[str] = []
            i = _here_bodies_end(command, end, pending, found)
            if bodies is not None:
                bodies.extend(found)
            if ends is not None:
                ends.extend([length] * len(found))
            out.append(ch)
            length += 1
            pending = []
            word_start = True
            continue
        else:
            if ch in "'\"":
                quote = ch
            word_start = ch in " \t" or ch in _PUNCTUATION
        out.append(command[i:end])
        length += len(out[-1])
        i = end
    return "".join(out)


def _decide_uncommented(command: str, cwd: str | os.PathLike[str] | None) -> str | None:
    """`_decide_joined`, then the same with comments and here-document bodies
    taken out (`_without_comments`), then on each of those bodies, its
    comments taken out, since a shell may be fed it as a script
    (`bash <<EOF`). A body is read by itself, and again after the lines up to
    its `<<`, since that shell starts in the directory and environment they
    leave. The later readings only ever add a refusal, so a `#` or `<<` they
    misjudge (`${x# #}`, `((#))`) loosens nothing; a command refused as typed
    keeps that reason.
    """
    reason = _decide_joined(command, cwd)
    if reason is not None:
        return reason
    bodies: list[str] = []
    ends: list[int] = []
    stripped = _without_comments(command, bodies, ends)
    if stripped != command:
        reason = _decide_joined(stripped, cwd)
        if reason is not None:
            return (
                "a quote in a comment or here-document body opens nothing in "
                "the shell, and the command is refused once comments and "
                f"here-document bodies are taken out: {reason}"
            )
    scripts = [(body, stripped[:end]) for body, end in zip(bodies, ends)]
    # Reading a body adds the bodies written inside it to the end of the list.
    for body, before in scripts:
        _spend()
        inner: list[str] = []
        inner_ends: list[int] = []
        script = _without_comments(body, inner, inner_ends)
        scripts.extend(
            (text, f"{before}\n{script[:end]}") for text, end in zip(inner, inner_ends)
        )
        reason = _decide_joined(script, cwd)
        if reason is not None:
            return (
                "a shell may run a here-document body as a script, and one "
                "here is refused when read by itself with its comments taken "
                f"out: {reason}"
            )
        # A body that is not shell text (one apostrophe in prose) would leave
        # the lines before it unparseable too, and refuse them for it.
        try:
            _tokenise(_decode_ansi_c(script))
        except ValueError:
            continue
        reason = _decide_joined(f"{before}\n{script}", cwd)
        if reason is not None:
            return (
                "a shell may run a here-document body as a script, which "
                "starts where the lines before it leave the shell, and one "
                f"here is refused when read after them: {reason}"
            )
    return None


def decide(command: str, cwd: str | os.PathLike[str] | None = None) -> str | None:
    """Return the reason the command is denied, or None to leave it alone."""
    # A program's command string is decided by a nested call, which shares the
    # deadline the outermost call set.
    global _deadline, _split_mode
    outermost = _deadline is None
    if outermost:
        _deadline = time.monotonic() + _BUDGET_SECONDS
    try:
        if not outermost:
            return _decide_uncommented(command, cwd)
        # Two readings of where one command ends: every `(` and `)` splits
        # ("plain"), or a process substitution stays one word of the command
        # that holds it ("joined", so `unset x <(:) $n` keeps `$n` with
        # `unset`). Neither alone sees everything: the joined reading folded a
        # `case` arm inside `<(...)` into the outer command, which the plain one
        # checks on its own. Refusing when either refuses means the joined
        # reading can only ever add refusals to the plain one. The joined
        # reading also carries this change's own rule for a name held in a
        # variable (#543), which needs a `$`. The readings differ only where a
        # `(` or a `$` is, written or produced by an escape the decoding
        # expands, so a command with none of them is read once: a second
        # reading costs a whole decision out of the shared budget.
        _split_mode = "plain"
        reason = _decide_uncommented(command, cwd)
        if reason is not None or not any(c in command for c in "($\\"):
            return reason
        _split_mode = "joined"
        return _decide_uncommented(command, cwd)
    except _OverBudget as exc:
        if outermost:
            return str(exc)
        raise
    finally:
        if outermost:
            _deadline = None
            _split_mode = "joined"


def _decide(command: str, cwd: str | os.PathLike[str] | None) -> str | None:
    cwd_path = Path(cwd) if cwd else _PROJECT_DIR
    if _SUBSTITUTION_RE.search(command) and (
        _GUARDED_WORD_RE.search(command)
        or _GUARDED_WORD_RE.search(_decode_ansi_c_anywhere(command))
    ):
        return (
            "a command substitution next to a guarded command: the guard "
            "cannot see what the shell would run, so it cannot check the "
            "command that would actually run"
        )
    # Everything below reads the command as bash would after decoding its
    # `$'...'` strings: `$'\x67it' diff ...` is `'git' diff ...` (#406).
    command = _decode_ansi_c(command)
    raw_wrapper = _backslash_wrapper(command)
    if raw_wrapper is not None:
        return (
            f"`{raw_wrapper}` is a wrapper spelled with a backslash. Claude "
            "Code's permission matcher cuts a word at its last `/` or `\\` and "
            "steps over the wrapper it finds, so the allow rule matched only "
            "the words after it; bash reads the backslash differently "
            "(`/usr/bin\\timeout` is the file `/usr/bintimeout`), so what runs "
            "is a file the guard never saw, and a redirection on the line is "
            "applied even when that file does not exist. Run the command "
            "without the wrapper"
        )
    try:
        tokens = _tokenise(command)
    except ValueError as exc:
        if _GUARDED_WORD_RE.search(command):
            return f"the guard could not parse this command ({exc}); rephrase it"
        return None
    try:
        # In order: an export reaches the commands bash runs *after* it, so
        # `git diff HEAD; export GIT_EXTERNAL_DIFF=prog` is left alone and
        # `export GIT_EXTERNAL_DIFF=prog; git diff HEAD` is not.
        exported = False
        allexport = False
        # Set to `source` or `.` once one has run earlier in this string.
        sourced = None
        changed = _arithmetic_anywhere(command, tokens)
        # A `cd` into the checkout adds the directory it moves to, and every
        # later command is checked from each directory the shell may be in;
        # one that may leave the checkout is `left` (#472).
        cdpath = "CDPATH" in command or "CDPATH" in os.environ
        directories = [cwd_path]
        left = None
        # `made` is set once a command that may make a directory entry has run
        # (here, or before the program that was handed this string), so a later
        # `cd` or `git -C` into a name the disk does not show yet counts as
        # leaving.
        made = _made_before
        # Taken from the end; an `eval` puts the commands of its string next.
        pending = _simple_commands(_loops_twice(tokens))[::-1]
        # What runs later than it is written is read again at the end, after
        # every change made in the string.
        functions, run_later = _run_later(command)
        later: list[list[str]] | None = _simple_commands(run_later)[::-1]
        while pending or later is not None:
            _spend()
            if not pending:
                # After every simple command passed on its own, so a refusal
                # there keeps its own reason.
                _check_redirected_groups(command)
                pending, later = later, None
                continue
            words = pending.pop()
            if left is not None and _GUARDED_WORD_RE.search(" ".join(words)):
                raise Denied(
                    f"`{left}` may move the shell out of this checkout before "
                    "the guarded command after it runs, and every path check "
                    "here resolves against the checkout: `cd /tmp && git diff "
                    "-- x .env` passed as two in-tree operands, then git ran "
                    "outside any repository, fell back to --no-index by itself "
                    "and printed /tmp/.env. It is the shell's spelling of "
                    "`git -C /tmp`, which is refused for the same reason. A cd "
                    "into a literal path inside the checkout (`cd tests`) is "
                    "not refused; otherwise run the command from the checkout "
                    "and name the paths"
                )
            if exported and _GUARDED_WORD_RE.search(" ".join(words)):
                raise Denied(
                    "an export-family name exported earlier in this string "
                    "(`export NAME=value`, `declare -x`, `typeset -x`, "
                    "`readonly`, a bare `export NAME` a later command assigns "
                    "to, or any assignment after `set -a`), or a setting in "
                    "front of the call of a function or of a special builtin "
                    "(`NAME=value exit`, `eval`, `:`), "
                    "is in this command's environment, which is the "
                    "reach of a leading `NAME=value` written after the verb "
                    "instead of before it: `export GIT_EXTERNAL_DIFF=prog; "
                    "git diff HEAD~1 HEAD` runs prog once per changed path "
                    "while the git command carries no assignment at all. Run "
                    "it without the export"
                )
            if changed is not None and _GUARDED_WORD_RE.search(" ".join(words)):
                raise Denied(
                    f"`{changed}` is assigned or unset earlier in this string, "
                    "and bash hands the change to every later command when the "
                    "name is already in the environment: `GIT_CONFIG_COUNT=0` "
                    "or `unset GIT_CONFIG_COUNT` switches off the "
                    "safe.bareRepository setting in .claude/settings.json, and "
                    "`HOME=dir` makes git read dir/.gitconfig; `read`, "
                    "`printf -v`, `let` and a `for` loop assign a name too, "
                    "as do `wait -p`, `local`, `$[ ]`, a `[[ ]]` number test "
                    "and a `{NAME}>file` redirection. "
                    "The guard's safe "
                    f"list is {', '.join(sorted(SAFE_ENV))}. Run the command "
                    "without it"
                )
            if sourced is not None and _GUARDED_WORD_RE.search(" ".join(words)):
                raise Denied(
                    f"`{sourced}` earlier in this string runs a file's text as "
                    "commands of this shell, and the guard cannot read that "
                    "text, so what it changes reaches the guarded command "
                    "after it: `source <(echo HOME=/tmp); git log -1` ran git "
                    "with HOME=/tmp, which makes git read /tmp/.gitconfig, and "
                    "`unset GIT_CONFIG_COUNT` there switches off "
                    "safe.bareRepository. Run the guarded command in a call "
                    "of its own"
                )
            # Armed after this command has been judged, so the rule stays
            # ordered: an export reaches what bash runs after it, never what
            # ran before it.
            # Read with any `then`, `do`, `{` or `command` in front taken off,
            # so the rules see the builtin or assignment behind it (#470).
            head = _command_words(words)
            if _exports_a_name(head) or (allexport and _is_bare_assignment(head)):
                exported = True
            if _sets_for_a_call(head, functions):
                exported = True
            if _turns_on_allexport(head):
                allexport = True
            # `source` and `.` run a file's text in this shell, as `eval` runs
            # its string, but the text is not in the command, so it cannot be
            # read the way `eval`'s is: `source <(echo HOME=/tmp)` and
            # `. /dev/stdin <<< HOME=/tmp` set HOME for a later git (#547).
            # A leading `NAME=value` or `time` (with its `-p`) does not stop
            # them either: `FOO=1 source x` and `time -p . x` keep the file's
            # assignments in this shell, so step over those, then over any
            # `command` or `builtin` behind them.
            h = head
            while True:
                i = 0
                while i < len(h) and _ASSIGNMENT_RE.match(h[i]):
                    i += 1
                if i < len(h) and h[i] == "time":
                    i += 1
                    while i < len(h) and h[i] == "-p":
                        i += 1
                if i == 0:
                    break
                h = _command_words(h[i:])
            if h[:1] in (["source"], ["."]):
                sourced = sourced or h[0]
            changed = changed or _changes_the_environment(head) or _descriptor_variable(words)
            for directory in directories:
                _check_command(words, directory, made=made)
            for directory in list(directories):
                moved = _directory_change(head, directory, cdpath, made)
                if isinstance(moved, Path):
                    if moved not in directories:
                        directories.append(moved)
                    # Each change multiplies the directories to check from.
                    if len(directories) > _MAX_DIRECTORIES:
                        left = left or " ".join(head)
                elif moved is not None:
                    left = left or moved
            made = made or not _makes_no_directory(head)
            # `eval 'unset GIT_CONFIG_COUNT'; git log -p` runs the string as
            # commands of this shell, so what they change reaches the git
            # command after it as though typed in place (#472).
            if head[:1] == ["eval"]:
                text = " ".join(head[2:] if head[1:2] == ["--"] else head[1:])
                try:
                    inner = _tokenise(text)
                    # The `$[ ]` and `[[ -eq ]]` readers look at the whole
                    # string, so the eval text gets the same read.
                    changed = changed or _arithmetic_anywhere(text, inner)
                    pending.extend(_simple_commands(_loops_twice(inner))[::-1])
                except ValueError:
                    if _GUARDED_WORD_RE.search(text):
                        raise Denied(
                            "the guard could not parse the string handed to "
                            "`eval`; rephrase it"
                        ) from None
        moved = left or changed or sourced or ("export" if exported else None)
        _check_fed_shells(command, directories, moved)
    except Denied as exc:
        return str(exc)
    return None


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
        command = payload.get("tool_input", {}).get("command", "")
        reason = decide(command, payload.get("cwd"))
    except Exception as exc:  # noqa: BLE001 - a broken guard must fail closed
        command = raw
        reason = f"guard-bash.py failed ({exc!r}); fix the hook before relying on it"
        if not _GUARDED_WORD_RE.search(raw):
            reason = None
    if reason is None:
        return 0
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
