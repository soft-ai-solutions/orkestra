"""Shell command segmentation for guards.

Splits a Bash command string into simple commands ("segments"), recursing into
`bash -c '...'`, `eval`, `$(...)` and backticks, skipping heredoc bodies, and
peeling wrappers (sudo, env, time, timeout, xargs, nohup, npx, uv run ...).

This is a guard heuristic, not a shell. It is tuned to never miss the common
forms an agent writes, and to avoid false positives from quoted text.
"""
from __future__ import annotations

import os
import re
import shlex
from typing import List, Optional, Tuple

SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", ";;", "|&", "{", "}"}
# reserved words that start/end compound commands: the word after them is a real command
LEADING_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!", "time", "{", "}"}
CLOSING_KEYWORDS = {"fi", "done", "esac"}
REDIRECT_OPS = {">", ">>", ">|", "&>", "&>>", "<", "<<", "<<<", "<>", ">&", "<&"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
MAX_DEPTH = 4
MAX_PARENS = 64      # open `( … )` around one command; each command keeps the list of them, so a run of `(` must not grow it
# Program name of the segment that marks a command nested deeper than MAX_DEPTH (bash -c / eval / $(...)) or MAX_PARENS: it
# cannot be analysed, so the guards must refuse it. Returning nothing would read as "nothing to check" and allow it.
NESTED_TOO_DEEP = "<orkestra-shell-nested-too-deep>"
# Opt-in (config: guards.test_syntax, default off): understand `[[ a > b ]]`, `(( n > 100 ))` and `$(( 5 > 3 ))` as
# comparisons instead of redirects. Off, those forms are read the strict 1.3.0 way (a `>` inside them counts as a
# write target — a false positive for read-only agents and before approval, never a missed write). The recogniser
# below is deliberately narrow and was checked against bash; it has NOT been checked against zsh on a Mac yet.
TEST_SYNTAX = False


class Segment:
    """One simple command. A plain class with dataclass semantics (init, eq, repr): importing `dataclasses` costs a
    hook 5 ms of start-up."""
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, program: str, args: Optional[List[str]] = None,
                 redirects: Optional[List[Tuple[str, str]]] = None, raw: str = ""):
        self.program = program           # basename of the executable, e.g. "git"
        self.args = [] if args is None else args
        self.redirects = [] if redirects is None else redirects     # (op, target)
        self.raw = raw
        self.scope: Tuple[int, ...] = ()  # subshells around the command (`( … )`, `$(…)`, `bash -c`): a `cd` ends with its scope

    def argv(self) -> List[str]:
        return [self.program] + self.args

    def __eq__(self, other: object) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return (self.program, self.args, self.redirects, self.raw) == (other.program, other.args, other.redirects, other.raw)

    def __repr__(self) -> str:
        return (f"Segment(program={self.program!r}, args={self.args!r}, redirects={self.redirects!r}, "
                f"raw={self.raw!r})")


# ---------------------------------------------------------------- pre-processing

_HEREDOC_WORD_RE = re.compile(r"-?[ \t]*((?:\\.|'[^'\n]*'|\"[^\"\n]*\"|[^\s;&|()<>'\"\\])+)")


def _heredoc_owner(line: str) -> List[str]:
    """Programs that read the heredoc opened on `line`: the command with the `<<` and what its output is piped into."""
    group: List[List[str]] = [[]]
    owners: List[str] = []
    opened = False

    def close() -> None:
        if opened:
            for words in group:
                keep, skip = [], False
                for w in words:
                    if skip or w in REDIRECT_OPS:
                        skip = not skip
                        continue
                    keep.append(w)
                peeled = _peel(keep)
                if peeled:
                    owners.append(program_name(peeled[0]))

    for tok in _tokenize(_space_operators(_strip_fd_numbers(line))):
        if tok in ("|", "|&"):
            group = group + [[]] if opened else [[]]
        elif tok in SEPARATORS:
            close()
            group, opened = [[]], False
        else:
            opened = opened or tok == "<<"
            group[-1].append(tok)
    close()
    return owners


def scan_heredocs(cmd: str, keep_shell: bool = True) -> Tuple[str, List[Tuple[List[str], str]]]:
    """(command without heredoc bodies, [(programs that read the body, body)]). With `keep_shell` a body that a shell
    reads stays in the text: it is commands.

    Quote-aware: `echo "a << b"`, `grep '<<EOF' f` and `$((1<<n))` open no heredoc. A body without its terminator is
    not taken for one either: dropping the rest of the command would hide every command after it from the guards."""
    if "<<" not in cmd:
        return cmd, []
    out: List[str] = []
    bodies: List[Tuple[List[str], str]] = []
    pending: List[str] = []
    frames: List[str] = [""]            # "" code, '"' double quotes, "(" `$(` or `(`, "`" backticks, "((" arithmetic
    missing: set = set()
    i, n, start, line_start = 0, len(cmd), 0, 0
    while i < n:
        ch, frame = cmd[i], frames[-1]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            frames.pop() if frame == '"' else frames.append('"')
        elif ch == "`":
            frames.pop() if frame == "`" else frames.append("`")
        elif ch == "$" and cmd.startswith("$((", i):
            frames.append("((")
            i += 3
            continue
        elif ch == "$" and cmd.startswith("$(", i):
            frames.append("(")
            i += 2
            continue
        elif frame == '"':
            pass
        elif ch == "'":
            j = i + 1
            ansi = i > 0 and cmd[i - 1] == "$"
            while j < n and cmd[j] != "'":
                j += 2 if ansi and cmd[j] == "\\" else 1
            i = j + 1
            continue
        elif ch == "(":
            if frame != "((" and cmd.startswith("((", i):
                frames.append("((")
                i += 2
                continue
            frames.append("(")
        elif ch == ")":
            if frame == "((":
                frames.pop()
                i += 2 if cmd.startswith("))", i) else 1
                continue
            if frame == "(":
                frames.pop()
        elif ch == "#" and frame != "((" and (i == 0 or cmd[i - 1] in " \t\n;&|("):
            j = cmd.find("\n", i)
            i = n if j < 0 else j
            continue
        elif ch == "<" and frame != "((" and cmd.startswith("<<", i):
            if cmd.startswith("<<<", i):
                i += 3
                continue
            m = _HEREDOC_WORD_RE.match(cmd, i + 2)
            if m:
                pending.append(re.sub(r"\\(.)|['\"]", r"\1", m.group(1)))
                i = m.end()
                continue
        elif ch == "\n":
            pos = i + 1
            owners = _heredoc_owner(cmd[line_start:i]) if pending else []
            out_end = i + 1
            for word in pending:
                m = None
                if word not in missing:
                    m = re.compile(r"^[ \t]*" + re.escape(word) + r"[ \t\r]*(?=$|[)\"`;]+[ \t]*$)", re.M).search(cmd, pos)
                if m is None:
                    missing.add(word)
                    continue
                body = cmd[pos:m.start()]
                bodies.append((owners, body))
                out.append(cmd[start:out_end])
                if keep_shell and any(o in SHELLS for o in owners):
                    out.append(scan_heredocs(body)[0] + "\n")
                pos = m.end() + (1 if cmd.startswith("\n", m.end()) else 0)
                start = out_end = pos
            pending = []
            i = line_start = pos
            continue
        i += 1
    out.append(cmd[start:])
    return "".join(out), bodies


def _strip_heredocs(cmd: str) -> str:
    """Remove heredoc bodies (they are data, not commands) — unless they are fed to a shell."""
    return scan_heredocs(cmd)[0]


def _extract_substitutions(cmd: str) -> Tuple[str, List[str]]:
    """Pull out $(...) and `...` bodies (outside single quotes). Returns (cmd_with_placeholders, bodies)."""
    bodies: List[str] = []
    out = []
    i, n = 0, len(cmd)
    in_single = False
    in_double = False
    while i < n:
        ch = cmd[i]
        if ch == "\\" and not in_single and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
            i += 1
            continue
        if not in_single and ch == "$" and i + 1 < n and cmd[i + 1] == "(" and not cmd.startswith("$((", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if cmd[j] == "(":
                    depth += 1
                elif cmd[j] == ")":
                    depth -= 1
                j += 1
            bodies.append(cmd[i + 2:j - 1])
            out.append(" __SUBST__" if cmd[j:j + 1] == "#" else " __SUBST__ ")   # `$(x)#y`: the # is mid-word, no comment
            i = j
            continue
        if not in_single and ch == "`":
            j = cmd.find("`", i + 1)
            if j == -1:
                j = n
            bodies.append(cmd[i + 1:j])
            out.append(" __SUBST__" if cmd[j + 1:j + 2] == "#" else " __SUBST__ ")
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), bodies


def _newlines_to_semicolons(cmd: str) -> str:
    out = []
    in_single = in_double = False
    i, n = 0, len(cmd)
    escaped_to = -1                 # index right after an escape pair: a `#` there continues the word (`x\ #` is no comment)
    parens: list = []               # per open `(` outside quotes: was it `$(`, `<(` or `>(` (a substitution)?
    subst_close = -2                # index of the last `)` that closed a substitution: a `#` right after it is mid-word
    while i < n:
        ch = cmd[i]
        if ch == "\\" and i + 1 < n and not in_single:        # inside '...' a backslash is a plain character
            if cmd[i + 1] == "\n":
                i += 2
                continue
            out.append(cmd[i:i + 2])
            i += 2
            escaped_to = i
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "(" and not in_single and not in_double:
            parens.append(i > 0 and cmd[i - 1] in "$<>")
        elif ch == ")" and not in_single and not in_double:
            if parens and parens.pop():
                subst_close = i
        elif ch == "\n" and not in_single and not in_double:
            out.append(" ; ")
            i += 1
            continue
        elif (ch == "#" and not in_single and not in_double and i != escaped_to and i - 1 != subst_close
              and (i == 0 or cmd[i - 1] in " \t\n;&|()")):
            # a comment runs to the end of ITS line only; the newline (next command) is kept
            j = cmd.find("\n", i)
            if j < 0:
                break
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_fd_numbers(cmd: str) -> str:
    """Drop the file-descriptor number glued to a redirect (`2>&1`, `2>/dev/null`, `1>>log`) outside quotes.

    shlex splits `2>&1` into "2", ">&", "1": without this the "2" became a stray argument (seen in the field as
    `orkestra --help 2>&1` → subcommand "2", and `npm i x 2>&1` → package "2"). `echo 2 > f` (spaced) is untouched.
    """
    out = []
    in_single = in_double = False
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and i + 1 < n and not in_single:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch.isdigit() and not in_single and not in_double and (i == 0 or cmd[i - 1] in " \t\n;&|("):
            j = i
            while j < n and cmd[j].isdigit():
                j += 1
            if j < n and cmd[j] in "<>" and j - i <= 2:
                out.append(" ")              # keep the operator apart from what came before (`true;2>f` → `true; >f`)
                i = j
                continue
        out.append(ch)
        i += 1
    return "".join(out)


_OPERATORS = sorted(SEPARATORS | REDIRECT_OPS, key=len, reverse=True)
_PUNCT = ";&|()<>"


def _space_operators(cmd: str) -> str:
    """Outside quotes, split a run of punctuation into real operators (`;>f` → `; > f`, `)>f` → `) > f`).

    shlex returns such a run as ONE unknown token, which hid the redirect behind it from the guards."""
    out: List[str] = []
    in_single = in_double = False
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and i + 1 < n and not in_single:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch in _PUNCT and not in_single and not in_double:
            j = i
            while j < n and cmd[j] in _PUNCT:
                j += 1
            run = cmd[i:j]
            if len(run) > 1 and run not in SEPARATORS and run not in REDIRECT_OPS:
                k = 0
                while k < len(run):
                    op = next((o for o in _OPERATORS if run.startswith(o, k)), run[k])
                    out.append(f" {op} ")
                    k += len(op)
                i = j
                continue
            out.append(run)
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


_AR_TOKEN = re.compile(r"\s*(?:(?P<opnd>\$?\w+|\$\{\w+\}|\$[#?])|(?P<inc>\+\+|--)|(?P<un>[!~])|(?P<pm>[-+])"
                       r"|(?P<bin>\*\*=?|<<=?|>>=?|<=|>=|==|!=|&&|\|\||[*/%&|^]=?|[-+]=|=|<|>|\?|:|,))")


def _is_arithmetic(body: str) -> bool:
    """operand (operator operand)* — one left-to-right pass (the regex this replaces could backtrack for minutes on
    `(( --------… ))`). Two operands in a row (`echo x`) is what a command looks like: not arithmetic."""
    pos, n = 0, len(body)
    want_operand, seen = True, False
    while True:
        m = _AR_TOKEN.match(body, pos)
        if not m:
            break
        pos = m.end()
        kind = m.lastgroup
        if want_operand:
            if kind == "opnd":
                want_operand, seen = False, True
            elif kind not in ("inc", "un", "pm"):       # prefix operators only
                return False
        else:
            if kind in ("bin", "pm"):
                want_operand = True
            elif kind != "inc":                         # postfix ++ / --
                return False
    return seen and not want_operand and not body[pos:].strip()


_ARITH_MAX = 200


def _lift_substitutions(body: str) -> Tuple[str, List[str]]:
    """(`body` with each `$( … )` replaced by 0, the substitutions themselves) — `(( $(wc -l < f) > 100 ))`."""
    if "$(" not in body:
        return body, []
    out: List[str] = []
    subs: List[str] = []
    i, n = 0, len(body)
    while i < n:
        if body.startswith("$(", i) and not body.startswith("$((", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if body[j] == "(":
                    depth += 1
                elif body[j] == ")":
                    depth -= 1
                j += 1
            if depth:                              # unbalanced: not something we understand
                return body, []
            subs.append(body[i:j])
            out.append("0")
            i = j
            continue
        out.append(body[i])
        i += 1
    return "".join(out), subs


def _strip_arithmetic(cmd: str, bare_ok: bool = True) -> str:
    """Replace `$(( expr ))` and `(( expr ))` by a plain word when — and only when — the body is unmistakably an
    arithmetic expression (operands separated by operators). `(( n > 100 ))` compares; it does not write a file
    named 100. Anything else (`((echo x > f))`, `( (cmd > f) )`) is left alone and parsed as commands."""
    if "((" not in cmd or "))" not in cmd:
        return cmd
    out: List[str] = []
    in_single = in_double = False
    i, n = 0, len(cmd)
    next_close = -1
    while i < n:
        ch = cmd[i]
        if ch == "\\" and i + 1 < n and not in_single:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and cmd.startswith("((", i + (1 if ch == "$" else 0)) \
                and (ch == "$" or (ch == "(" and not in_double and bare_ok)):
            start = i + (3 if ch == "$" else 2)
            if next_close < start:                       # position of the next `)`, found once per stretch
                next_close = cmd.find(")", start)
                if next_close < 0:
                    next_close = n + _ARITH_MAX + 9
            j, depth, end = start, 0, -1
            # bounded look-ahead, and none at all when no `)` is near: a run of `(` must stay linear
            limit = min(n, start + _ARITH_MAX + 2) if next_close - start <= _ARITH_MAX else start
            while j < limit:
                if cmd[j] == "(":
                    depth += 1
                elif cmd[j] == ")":
                    if depth:
                        depth -= 1
                    else:
                        end = j if cmd.startswith("))", j) else -1      # the closing pair must be adjacent: `))`
                        break
                j += 1
            if end >= 0:
                body, subs = _lift_substitutions(cmd[start:end])
                if _is_arithmetic(body.replace("(", " ").replace(")", " ")):
                    # command substitutions inside the expression still run: keep them for the analysis
                    out.append(("0" if ch == "$" else " true ") + "".join(f" {x}" for x in subs) + " ")
                    i = end + 2
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _tokenize(cmd: str) -> List[str]:
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()<>")
        lex.whitespace_split = True
        lex.commenters = ""                        # comments are removed in _newlines_to_semicolons; a mid-word # is data
        return list(lex)
    except ValueError:
        # unbalanced quotes: degrade to a crude split that still exposes words
        crude = re.sub(r"([;&|()<>])", r" \1 ", cmd.replace('"', " ").replace("'", " "))
        return crude.split()


# ---------------------------------------------------------------- wrappers

_WIN_EXT_RE = re.compile(r"\.(?:exe|cmd|bat)$", re.I)


def program_name(word: str) -> str:
    """`/usr/bin/git`, `git.exe`, `C:\\\\Git\\\\bin\\\\git.exe` -> `git`."""
    name = os.path.basename(word)
    if _WIN_EXT_RE.search(name):
        name = _WIN_EXT_RE.sub("", name.replace("\\", "/").rsplit("/", 1)[-1]).lower()
    return name


# npm package -> the command it installs, for tools the guards know by command name
_TOOL_PACKAGES = {"expo-cli": "expo", "netlify-cli": "netlify", "firebase-tools": "firebase",
                  "@shopify/cli": "shopify", "aws-cdk": "cdk", "@railway/cli": "railway"}
# tools that `pnpm <tool>` / `yarn <tool>` / `bun <tool>` runs from node_modules/.bin without `exec`
_LOCAL_BINS = {"wrangler", "vercel", "netlify", "firebase", "eas", "eas-cli", "expo", "prisma", "supabase", "drizzle-kit", "serverless",
               "sls", "cdk", "shopify", "railway"} | set(_TOOL_PACKAGES)
_RUN_VALUE_FLAGS = ("-p", "--package", "-w", "--workspace", "-F", "--filter", "-C", "--dir", "--cwd", "--prefix")


def _run_package(t: List[str]) -> List[str]:
    """The command of `npx [flags] <package>[@version] args` once the runner itself is removed."""
    while t and t[0].startswith("-"):
        flag = t.pop(0)
        if flag in ("-c", "--call") and t:
            return ["sh", "-c", t[0]]
        if flag in _RUN_VALUE_FLAGS and t:
            t.pop(0)
    if t:
        name = re.sub(r"(?<=.)@[^/@]*$", "", t[0])
        t[0] = _TOOL_PACKAGES.get(name, name)
    return t


def _runner_rest(head: str, t: List[str]) -> Optional[List[str]]:
    """What `npm exec`, `pnpm exec|dlx`, `yarn exec|dlx`, `bun x` and `pnpm|yarn|bun <known tool>` run; None otherwise."""
    k = 1
    while k < len(t) and t[k].startswith("-"):
        k += 2 if t[k] in _RUN_VALUE_FLAGS and not (head == "pnpm" and t[k] == "-w") else 1    # pnpm -w: the root
    if k >= len(t):
        return None
    if t[k] in {"npm": ("exec", "x"), "pnpm": ("exec", "dlx"), "yarn": ("exec", "dlx"), "bun": ("x",)}[head]:
        return _run_package(t[k + 1:])
    if head != "npm":
        k += t[k] == "run" and k + 1 < len(t)
        if t[k] in _LOCAL_BINS:
            return _run_package(t[k:])
    return None


# wrappers that only run the command after their own options: {name: options that take a separate value}
_PLAIN_WRAPPERS = {
    "command": (), "builtin": (), "nohup": (), "unbuffer": (), "setsid": (), "coproc": (),
    "exec": ("-a",), "caffeinate": ("-t", "-w"), "time": ("-o", "-f", "--output", "--format"),
    "nice": ("-n", "--adjustment"), "stdbuf": ("-i", "-o", "-e", "--input", "--output", "--error"),
    "ionice": ("-c", "-n", "-p", "--class", "--classdata"), "arch": ("-arch", "-e", "-d"), "watch": ("-n", "--interval"),
}


def _peel(tokens: List[str]) -> List[str]:
    """Remove env assignments and transparent wrappers from the front of a simple command."""
    t = list(tokens)
    changed = True
    guard = 0
    while t and changed and guard < 20:
        guard += 1
        changed = False
        while t and t[0] in LEADING_KEYWORDS:
            if t.pop(0) == "time" and t[:1] == ["-p"]:
                t.pop(0)
            changed = True
        if t and t[0] in ("for", "select", "case"):
            # `for x in a b; do ...` — the header is not a command; the body follows a separator
            return []
        if t and t[0] in ("[[", "["):
            return t[:1]
        while t and re.match(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=", t[0]):
            t.pop(0)
            changed = True
        if not t:
            break
        head = program_name(t[0])
        if head in ("sudo", "doas"):
            t.pop(0)
            while t and t[0].startswith("-"):
                flag = t.pop(0)
                if flag in ("-u", "-g", "-C", "-h", "-p", "-U") and t:
                    t.pop(0)
            changed = True
        elif head == "env":
            t.pop(0)
            while t and (t[0].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t[0])):
                flag = t.pop(0)
                split = None                    # `env -S "git push"`: the string is the command line
                if flag in ("-S", "--split-string"):
                    split = t.pop(0) if t else ""
                elif flag.startswith("--split-string=") or re.match(r"^-S.", flag):
                    split = flag.split("=", 1)[1] if flag.startswith("--") else flag[2:]
                if split is not None:
                    t = _tokenize(split) + t
                elif flag in ("-u", "--unset", "-C", "--chdir") and t:
                    t.pop(0)
            changed = True
        elif head in _PLAIN_WRAPPERS:
            t.pop(0)
            while t and t[0].startswith("-"):
                if t.pop(0) in _PLAIN_WRAPPERS[head] and t:
                    t.pop(0)
            if head == "watch" and t:
                t = ["sh", "-c", " ".join(t)]
            changed = True
        elif head == "rtk" and len(t) > 1:              # output filter: `rtk git push`, `rtk proxy git push`
            t.pop(0)
            while t and t[0].startswith("-"):
                t.pop(0)
            if len(t) > 1 and t[0] in ("proxy", "err", "test", "summary"):
                t.pop(0)
            changed = True
        elif head == "flock" or (head == "script" and len(t) > 1):
            t.pop(0)
            command = None
            while t and t[0].startswith("-"):
                flag = t.pop(0)
                if head == "script" and re.match(r"^-[a-z]*c$", flag) and t:
                    command = t[0]
                if (flag in ("-w", "--timeout", "-E", "-t") or command) and t:
                    t.pop(0)
            t = ["sh", "-c", command] if command else t[1:]       # the first word is the lock / transcript file
            if t[:1] == ["-c"]:
                t = ["sh"] + t
            changed = True
        elif head in ("timeout", "gtimeout"):
            t.pop(0)
            while t and t[0].startswith("-"):
                flag = t.pop(0)
                if flag in ("-s", "--signal", "-k", "--kill-after") and t:
                    t.pop(0)
            if t and re.match(r"^\d+(\.\d+)?[smhd]?$", t[0]):
                t.pop(0)
            changed = True
        elif head == "xargs":
            t.pop(0)
            while t and t[0].startswith("-"):
                flag = t.pop(0)
                if flag in ("-I", "-L", "-n", "-P", "-s", "-d", "-E", "-a", "-J", "-R", "-S", "--max-args", "--max-procs",
                            "--max-chars", "--delimiter", "--arg-file") and t:
                    t.pop(0)
            changed = True
        elif head in ("npx", "bunx", "pnpx"):
            t = _run_package(t[1:])
            changed = True
        elif head == "corepack" and t[1:2] and t[1] in ("npm", "pnpm", "yarn"):
            t.pop(0)
            changed = True
        elif head in ("npm", "pnpm", "yarn", "bun") and _runner_rest(head, t) is not None:
            t = _runner_rest(head, t) or []
            changed = True
        elif head in ("uv", "poetry", "pipenv", "hatch", "rye", "pdm") and len(t) > 1 and t[1] == "run":
            t = t[2:]
            while t and t[0].startswith("-"):
                flag = t.pop(0)
                if flag in ("--with", "--python", "-p", "--project", "--directory", "--env-file", "--group") and t:
                    t.pop(0)
            changed = True
        elif head == "bundle" and len(t) > 1 and t[1] == "exec":
            t = t[2:]
            changed = True
    return t


_PLAIN_SH_RE = re.compile(r"(?:^|[\s;&|(/'\"])(?:sh|dash|ash|ksh|mksh|fish|busybox|csh|tcsh)(?=[\s;&|)'\"]|$)")
_TEST_LEADERS = {"if", "then", "elif", "else", "do", "while", "until", "!", "time", "{"}
_WORD_END = " \t\n;&|()<>"


def _word_end(cmd: str, i: int) -> Tuple[int, bool]:
    """(index after the shell word starting at i, whether the word is bare: no quotes, no backslash)."""
    n, bare = len(cmd), True
    while i < n:
        ch = cmd[i]
        if ch in _WORD_END:
            break
        if ch == "\\":
            bare = False
            i += 2
            continue
        if ch == "'":
            bare = False
            j = cmd.find("'", i + 1)
            i = n if j < 0 else j + 1
            continue
        if ch == '"':
            bare = False
            i += 1
            while i < n and cmd[i] != '"':
                i += 2 if cmd[i] == "\\" else 1
            i += 1
            continue
        i += 1
    return min(i, n), bare


def _strip_tests(cmd: str) -> str:
    """Replace a real `[[ … ]]` conditional by `[[ ]]`: inside it `<`, `>`, `&&`, `||` and parentheses are part of
    the test, not redirects or separators (`[[ -f a && $x > 3 ]]` writes nothing).

    "Real" is decided on the source text, where quoting is still visible: the opener must be a BARE `[[` word at
    command position (start, after `; & | (` or a newline, or after bare reserved words that are themselves at
    command position) and a bare `]]` word must close it. `'[[' x > f`, `\\[[ x > f`, `echo [[ x > f`,
    `echo then [[ x > f` and `X=1 [[ x > f` are ordinary commands — bash writes f — and are left alone."""
    if "[[" not in cmd or "]]" not in cmd:
        return cmd
    out: List[str] = []
    i, n = 0, len(cmd)
    cmdpos, no_close = True, False
    while i < n:
        ch = cmd[i]
        if ch in " \t":
            out.append(ch)
            i += 1
            continue
        if ch in ";&|(\n":
            out.append(ch)
            i += 1
            cmdpos = True
            continue
        if ch in "<>)":
            out.append(ch)
            i += 1
            cmdpos = False
            continue
        j, bare = _word_end(cmd, i)
        word = cmd[i:j]
        if cmdpos and bare and word == "[[" and not no_close:
            k, end = j, -1
            while k < n:                              # the closing bare `]]` word
                if cmd[k] in _WORD_END:
                    k += 1
                    continue
                k2, b2 = _word_end(cmd, k)
                if b2 and cmd[k:k2] == "]]":
                    end = k
                    break
                k = max(k2, k + 1)
            if end < 0:
                no_close = True                       # none from here on either: never search again (stay linear)
            else:
                inner = cmd[j:end]
                if not any(x in inner for x in ("<(", ">(", "`", "$(")):
                    out.append("[[ ]]")               # $(…) bodies were extracted before and are analysed on their own
                    i = end + 2
                    cmdpos = False
                    continue
        if not (cmdpos and bare and word in _TEST_LEADERS):
            cmdpos = False
        out.append(word)
        i = max(j, i + 1)
    return "".join(out)


# ---------------------------------------------------------------- public api

def segments(cmd: str, _depth: int = 0, _plain_sh: Optional[bool] = None) -> List[Segment]:
    if not cmd:
        return []
    if _depth > MAX_DEPTH:
        return [Segment(program=NESTED_TOO_DEEP, raw=cmd[:200])] if cmd.strip() else []
    if _plain_sh is None:
        # `[[ … ]]` and `(( … ))` are syntax in bash/zsh only. If a plain POSIX shell is involved anywhere in the
        # command (`sh -c`, `dash <<EOF`), they are ordinary commands there and their `>` DOES write a file.
        _plain_sh = bool(_PLAIN_SH_RE.search(cmd))
    cmd = _strip_heredocs(cmd)
    if TEST_SYNTAX:
        cmd = _strip_arithmetic(cmd, bare_ok=not _plain_sh)
    cmd, bodies = _extract_substitutions(cmd)
    if TEST_SYNTAX and not _plain_sh:
        cmd = _strip_tests(cmd)
    cmd = _newlines_to_semicolons(cmd)
    cmd = _strip_fd_numbers(cmd)
    cmd = _space_operators(cmd)
    tokens = _tokenize(cmd)
    result: List[Segment] = []
    scope: List[int] = []               # ids of the open `( … )` around the current command
    scopes = 0
    finds: List[Segment] = []

    def nested(text: str, subshell: bool = True) -> List[Segment]:
        nonlocal scopes
        inner = segments(text, _depth + 1, _plain_sh)
        scopes += 1
        for seg in inner:
            seg.scope = (*scope, *((scopes,) if subshell else ()), *seg.scope)
        return inner

    def piped_text(seg: Segment) -> List[Segment]:
        """`echo "git push" | bash`: the text is the program. Only literal text can be read here."""
        before = result[-1] if result else None
        if last_sep not in ("|", "|&") or before is None or before.program not in ("echo", "printf") \
                or any(not a.startswith("-") for a in seg.args):
            return []
        words = [a for i, a in enumerate(before.args) if not (i == 0 and re.match(r"^-[neE]+$|^--$", a))]
        return nested(" ".join(words).replace("\\n", "\n"))

    def simple(words: List[str], redirects: List[Tuple[str, str]], raw: str) -> List[Segment]:
        """The segment(s) of one simple command: `bash -c '…'`, `eval …` and `find -exec …` are followed."""
        peeled = _peel(words)
        if not peeled:
            if any(t for _, t in redirects):  # `exec 3>file`, `> file`, `X=1 >file`: no program, but a file is written
                peeled = [":"]
            else:
                return []
        prog, args = program_name(peeled[0]), peeled[1:]
        if prog in SHELLS or prog == "su":
            inner = _shell_c_arg(args)
            if inner is not None and prog in SHELLS:
                return nested(inner)
        if prog == "eval":
            return nested(" ".join(args), subshell=False)
        seg = Segment(program=prog, args=args, redirects=redirects, raw=raw)
        seg.scope = tuple(scope)
        if prog == "su":
            return [seg] + (nested(inner) if inner is not None else [])
        out = [seg]
        if prog == "find":
            finds.append(seg)
        if prog in SHELLS:                    # `bash <<< "git push"`
            for op, target in redirects:
                if op == "<<<":
                    out += nested(target)
            out += piped_text(seg)
        return out

    for body in bodies:
        result.extend(nested(body))

    current: List[str] = []
    last_sep = ""
    unfollowed, too_deep = 0, False     # `(` past MAX_PARENS that are open now; whether there was one at all

    def flush() -> None:
        if not current:
            return
        words: List[str] = []
        redirects: List[Tuple[str, str]] = []
        k = 0
        while k < len(current):
            tok = current[k]
            if tok in REDIRECT_OPS:
                target = current[k + 1] if k + 1 < len(current) else ""
                if tok in (">&", "<&") and re.match(r"^\d+$|^-$", target):
                    k += 2
                    continue
                redirects.append((tok, target))
                k += 2
                continue
            words.append(tok)
            k += 1
        redirects = list(dict.fromkeys(redirects))      # `> f > f > f …`: one target, checked once
        # `find . \\( -name a \\) -exec x {} \\; -delete`: the escaped `( ) ;` read like operators here, but a "command" that
        # starts with an option is the rest of the find
        prev = result[-1] if result else None
        rest = words[1:] if words[:1] == ["!"] else words
        if prev is not None and prev.program == "find" and last_sep in ("(", ")", ";") and rest and rest[0].startswith("-"):
            prev.args = prev.args + ([";"] if last_sep == ";" else []) + words
            prev.redirects = prev.redirects + redirects
        else:
            result.extend(simple(words, redirects, " ".join(current)))
        current.clear()

    for tok in tokens:
        if tok in SEPARATORS or (tok in CLOSING_KEYWORDS and not current):
            flush()
            last_sep = tok
            if tok == "(":
                if len(scope) < MAX_PARENS:
                    scopes += 1
                    scope.append(scopes)
                else:
                    unfollowed += 1
                    too_deep = True
            elif tok == ")":
                if unfollowed:
                    unfollowed -= 1
                elif scope:
                    scope.pop()
        else:
            current.append(tok)
    flush()
    for seg in list(finds):
        for words in find_commands(seg.args):
            scope = list(seg.scope)
            result.extend(simple(words, [], " ".join(words)))
    if too_deep:
        result.append(Segment(program=NESTED_TOO_DEEP, raw=cmd[:200]))
    return result


def find_roots(args: List[str]) -> List[str]:
    """The start paths of a `find` command line (`.` when none is given)."""
    out: List[str] = []
    for x in args:
        if x in ("-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x") and not out:
            continue
        if x.startswith("-") or x in ("!", ";"):
            break
        out.append(x)
    return out or ["."]


def find_matches(args: List[str]) -> List[str]:
    """What `{}` stands for: every start path, joined with each `-name` pattern that is not negated."""
    names = [args[i + 1] for i, x in enumerate(args[:-1])
             if x in ("-name", "-iname") and (i == 0 or args[i - 1] not in ("!", "-not"))]
    roots = find_roots(args)
    return [r.rstrip("/") + "/" + n for r in roots for n in names] if names else roots


def find_commands(args: List[str]) -> List[List[str]]:
    """The commands of `-exec … ;`, `-execdir`, `-ok` and `-okdir`, with `{}` replaced by what it stands for."""
    out: List[List[str]] = []
    i, n = 0, len(args)
    while i < n:
        if args[i] not in ("-exec", "-execdir", "-ok", "-okdir"):
            i += 1
            continue
        i += 1
        words: List[str] = []
        found = find_matches(args)
        while i < n and args[i] not in (";", "+"):
            words += found if args[i] == "{}" else [args[i].replace("{}", found[0])]
            i += 1
        if words:
            out.append(words)
    return out


def _shell_c_arg(args: List[str]) -> Optional[str]:
    for i, a in enumerate(args):
        if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
            return args[i + 1] if i + 1 < len(args) else ""
    return None


# ---------------------------------------------------------------- git helpers

GIT_GLOBAL_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--super-prefix",
                         "--config-env", "--list-cmds", "--attr-source"}


class GitCall:
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, sub: str, args: List[str], globals: Optional[List[str]] = None):
        self.sub = sub
        self.args = args
        self.globals = [] if globals is None else globals

    def __eq__(self, other: object) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return (self.sub, self.args, self.globals) == (other.sub, other.args, other.globals)

    def __repr__(self) -> str:
        return f"GitCall(sub={self.sub!r}, args={self.args!r}, globals={self.globals!r})"


def git_call(seg: Segment) -> Optional[GitCall]:
    if seg.program != "git":
        return None
    a = list(seg.args)
    g: List[str] = []
    while a and a[0].startswith("-"):
        flag = a.pop(0)
        g.append(flag)
        if flag in GIT_GLOBAL_WITH_VALUE and a:
            g.append(a.pop(0))
    if not a:
        return GitCall(sub="", args=[], globals=g)
    return GitCall(sub=a[0], args=a[1:], globals=g)


def short_flags(args: List[str]) -> set:
    """Letters of single-dash flag clusters: ['-am', '-n'] -> {'a','m','n'}."""
    out = set()
    for x in args:
        if re.match(r"^-[A-Za-z]+$", x):
            out |= set(x[1:])
    return out


def positional(args: List[str], with_value: Tuple[str, ...] = ()) -> List[str]:
    out, skip = [], False
    for x in args:
        if skip:
            skip = False
            continue
        if x == "--":
            continue
        if x.startswith("-"):
            if x in with_value:
                skip = True
            continue
        out.append(x)
    return out
