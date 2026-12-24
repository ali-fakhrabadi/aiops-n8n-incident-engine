"""Which suggested commands may be shown to an operator.

Commands are never executed by this system; a human copies them. They are still checked,
because a model can be wrong or manipulated (a log line saying "run rm -rf /" is
attacker-controlled input), and an operator under pressure may paste what they are given.

The policy is an allowlist of read-only diagnostics, not a blocklist of dangerous ones:
anything it does not recognise is rejected. Shell syntax (pipes, redirection, command
chaining, substitution, variables, history expansion) is rejected outright, so a command
is exactly one program with literal arguments.

An allowed program is not harmless with every argument (`date -s`, `hostname x`, `ss -K`,
`ip link s eth0 down`), so programs that can also change, write or reveal something have
a check of their own. Long options are matched by prefix, because GNU tools accept any
unambiguous abbreviation, and short ones inside a cluster (`-tnK`).
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Callable, Mapping, Sequence

MAX_LENGTH = 300
_SHELL_SYNTAX = re.compile(r"[;&|<>`$\\!\x00-\x1f\x7f]")
_ELEVATION = frozenset({"sudo", "su", "doas", "pkexec", "runuser"})
# Where a program given with its path may live: /tmp/docker is not docker.
_PROGRAM_DIRECTORIES = frozenset({"/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin"})

Check = Callable[[Sequence[str]], str | None]


def _any_args(_args: Sequence[str]) -> str | None:
    return None


def _no_args(args: Sequence[str]) -> str | None:
    return "takes no arguments here" if args else None


def _all_of(*checks: Check) -> Check:
    def check(args: Sequence[str]) -> str | None:
        return next((reason for one in checks if (reason := one(args)) is not None), None)

    return check


def _matches(arg: str, flags: Sequence[str]) -> bool:
    """Whether `arg` is one of `flags`: abbreviated, with a value, or in a cluster."""
    if arg.startswith("--"):
        name = arg.split("=", 1)[0]
        return len(name) > len("--") and any(flag.startswith(name) for flag in flags)
    if not arg.startswith("-"):
        return False
    letters = {flag[1] for flag in flags if len(flag) == len("-x")}
    return arg in flags or any(letter in letters for letter in arg[1:])


def _without(*flags: str, reason: str) -> Check:
    """None of these options. A cluster is read letter by letter, so the attached value
    of another option (`-ufoo`) may be refused by mistake; never the other way round."""

    def check(args: Sequence[str]) -> str | None:
        found = next((arg for arg in args if _matches(arg, flags)), None)
        return f"{found} {reason}" if found is not None else None

    return check


def _requires(flag: str, reason: str) -> Check:
    def check(args: Sequence[str]) -> str | None:
        return None if any(arg == flag or arg.startswith(flag) for arg in args) else reason

    return check


def _subcommands(allowed: Mapping[str, Check], valued: frozenset[str] = frozenset()) -> Check:
    """The first argument that is not an option (or an option's value) must be allowed."""

    def check(args: Sequence[str]) -> str | None:
        index = 0
        while index < len(args) and args[index].startswith("-"):
            index += 2 if args[index] in valued else 1
        if index >= len(args):
            return "needs a read-only subcommand"
        sub = args[index]
        if sub not in allowed:
            return f"'{sub}' is not a read-only subcommand"
        return allowed[sub](args[index + 1 :])

    return check


def _positionals(args: Sequence[str], valued: frozenset[str] = frozenset()) -> list[str]:
    """Arguments that are neither options nor the separate value of one in `valued`."""
    found = []
    index = 0
    while index < len(args):
        if args[index] in valued:
            index += 2
            continue
        if not args[index].startswith("-") or args[index] == "-":
            found.append(args[index])
        index += 1
    return found


# Files whose content may be shown: logs, and what the kernel says about the host.
_READABLE_FILES = frozenset({"/etc/os-release", "/etc/resolv.conf", "/etc/hosts"})
_READABLE_TREES = ("/proc/", "/sys/", "/var/log/")
# Per process, /proc also holds the environment (secrets), the memory, and links to any
# file of the host (/proc/1/root/etc/shadow).
_PRIVATE_PROC = frozenset({"environ", "root", "cwd", "exe", "fd", "fdinfo", "map_files", "mem"})
_PRIVATE_PROC_FILES = frozenset({"/proc/kcore", "/proc/kmsg", "/proc/keys"})
_GLOB = re.compile(r"[*?\[\]{}~]")


def _outside(path: str) -> bool:
    """Whether a file is outside the diagnostic paths once `..` and `//` are resolved."""
    if not path.startswith("/"):
        return True
    normal = posixpath.normpath(path).replace("//", "/")
    if normal in _READABLE_FILES:
        return False
    if not normal.startswith(_READABLE_TREES) or normal in _PRIVATE_PROC_FILES:
        return True
    parts = normal.split("/")[1:]
    if parts[0] == "proc" and _PRIVATE_PROC.intersection(parts):
        return True
    if not _GLOB.search(path):
        return False
    # The shell expands a wildcard after this check: `.?` can match `..`, and one under
    # /proc can match the private files. Only a plain * in a log's file name may stay.
    directory, name = posixpath.split(path)
    plain = not _GLOB.search(directory) and not _GLOB.search(name.replace("*", ""))
    return parts[0] == "proc" or not plain or name.startswith(".")


def _reads(valued: frozenset[str] = frozenset(), *, pattern_first: bool = False) -> Check:
    """Every file named must be a diagnostic one, and there must be one to read."""

    def check(args: Sequence[str]) -> str | None:
        files = _positionals(args, valued)[1 if pattern_first else 0 :]
        if not files:
            return "needs a file"
        outside = next((name for name in files if _outside(name)), None)
        return f"{outside} is outside the diagnostic paths" if outside else None

    return check


_FOLLOW = _without("-f", "--follow", "-F", reason="never ends")
_WATCH = _without("-w", "--watch", "--watch-only", reason="never ends")
# Another daemon, or client configuration (credential helpers, plugins) from a file.
_DOCKER_LOCAL = _without(
    "-H",
    "--host",
    "-c",
    "--context",
    "--config",
    "--tlscacert",
    reason="points docker at something else",
)

_DOCKER_READ = {
    "ps": _any_args,
    "logs": _FOLLOW,
    "inspect": _any_args,
    "stats": _requires("--no-stream", "docker stats needs --no-stream"),
    "top": _any_args,
    "port": _any_args,
    "diff": _any_args,
    "images": _any_args,
    "info": _any_args,
    "version": _any_args,
    "events": _requires("--until", "docker events needs --until, or it never ends"),
}
_DOCKER_COMPOSE_READ = {
    "ps": _any_args,
    "logs": _FOLLOW,
    "top": _any_args,
    "config": _without("-o", "--output", "--lock-image-digests", reason="writes a file"),
    "images": _any_args,
    "port": _any_args,
    "ls": _any_args,
    "version": _any_args,
}
_LISTING = {"ls": _any_args, "inspect": _any_args}

# Options that take a value, so the value is not mistaken for the subcommand.
_COMPOSE_VALUED = frozenset(
    {
        "-p",
        "--project-name",
        "-f",
        "--file",
        "--project-directory",
        "--profile",
        "--env-file",
        "--ansi",
    }
)
_DOCKER_VALUED = frozenset({"-l", "--log-level"})

_DOCKER_COMMANDS = _subcommands(
    {
        **_DOCKER_READ,
        "compose": _subcommands(_DOCKER_COMPOSE_READ, _COMPOSE_VALUED),
        "container": _subcommands({**_LISTING, "logs": _FOLLOW, "top": _any_args}),
        "image": _subcommands(_LISTING),
        "network": _subcommands(_LISTING),
        "volume": _subcommands(_LISTING),
        "system": _subcommands({"df": _any_args, "info": _any_args}),
    },
    _DOCKER_VALUED,
)


def _docker(args: Sequence[str]) -> str | None:
    # Only the options before the subcommand are docker's own.
    end = next((i for i, arg in enumerate(args) if not arg.startswith("-")), len(args))
    return _DOCKER_LOCAL(args[:end]) or _DOCKER_COMMANDS(args)


_SYSTEMCTL = _all_of(
    _without("-H", "--host", "-M", "--machine", reason="connects somewhere else"),
    _subcommands(
        dict.fromkeys(
            (
                "status",
                "show",
                "cat",
                "is-active",
                "is-enabled",
                "is-failed",
                "list-units",
                "list-timers",
                "list-unit-files",
            ),
            _any_args,
        )
    ),
)

_JOURNALCTL = _without(
    "-f",
    "--follow",
    "--vacuum-size",
    "--vacuum-time",
    "--vacuum-files",
    "--rotate",
    "--flush",
    "--sync",
    "--relinquish-var",
    "--smart-relinquish-var",
    "--setup-keys",
    "--update-catalog",
    "--cursor-file",
    reason="is not a read-only journalctl option",
)

_KUBECTL_RAW = _without("--raw", reason="can read anything")


def _kubectl_get(args: Sequence[str]) -> str | None:
    """`get secret -o yaml` prints the secrets themselves."""
    for arg in args:
        kinds = (part.split("/")[0].split(".")[0].lower() for part in arg.split(","))
        if any(kind in ("secret", "secrets") for kind in kinds):
            return "prints secrets"
    # Only the exact short flag: `-w` is also a letter of `-owide`.
    if "-w" in args:
        return "-w never ends"
    long_options = [arg for arg in args if arg.startswith("--")]
    return _KUBECTL_RAW(long_options) or _WATCH(long_options)


_KUBECTL = _all_of(
    _without(
        "--kubeconfig", "--token", "--server", "--as", reason="changes who or what it talks to"
    ),
    _subcommands(
        {
            **dict.fromkeys(("describe", "top", "explain", "version", "api-resources"), _any_args),
            "get": _kubectl_get,
            "logs": _FOLLOW,
            "events": _WATCH,
            "cluster-info": _no_args,
        },
        frozenset({"-n", "--namespace", "--request-timeout"}),
    ),
)

# `ip` accepts abbreviations: `ip link s eth0 down` is `ip link set`. Only these words
# are read-only, so anything else in the action's place is refused.
_IP_FLAGS = re.compile(r"-(4|6|s|d|o|c|j|p|h|br|brief|stats|statistics|details|oneline|json|color)")
_IP_OBJECTS = frozenset(
    {
        *("a", "addr", "address", "l", "link", "r", "route", "ro", "rule"),
        *("n", "neigh", "neighbour", "neighbor", "netns", "maddress"),
    }
)
_IP_ACTIONS = frozenset({"show", "list", "ls", "lst", "get"})


def _ip(args: Sequence[str]) -> str | None:
    words = list(args)
    while words and words[0].startswith("-"):
        if not _IP_FLAGS.fullmatch(words[0]):
            return f"option {words[0]} is not a read-only one"
        words.pop(0)
    if not words:
        return "needs an object to show"
    if words[0] not in _IP_OBJECTS:
        return f"'ip {words[0]}' is not a read-only listing"
    if len(words) > 1 and words[1] not in _IP_ACTIONS:
        return f"'ip {words[0]} {words[1]}' changes the network, or is not known not to"
    return None


_CURL_FLAGS = frozenset(
    {
        "-s",
        "-S",
        "-sS",
        "-Ss",
        "-f",
        "-fsS",
        "-sSf",
        "-I",
        "--head",
        "-i",
        "-v",
        "-L",
        "--silent",
        "--show-error",
        "--fail",
    }
)
_CURL_VALUED = frozenset({"--max-time", "-m", "--connect-timeout", "-w", "--write-out"})
# `-w @file` reads its format from a file, `%output{file}` and `%header` parts may write.
_CURL_FORMAT_FILES = re.compile(r"^@|%output", re.IGNORECASE)


def _curl(args: Sequence[str]) -> str | None:
    """GET or HEAD a URL and look at the answer; nothing that sends data or writes files."""
    urls = 0
    index = 0
    while index < len(args):
        arg = args[index]
        value = args[index + 1] if index + 1 < len(args) else ""
        if arg in ("-w", "--write-out") and _CURL_FORMAT_FILES.search(value):
            return "this output format can read or write files"
        if arg in _CURL_FLAGS:
            index += 1
        elif arg in _CURL_VALUED or (arg in ("-o", "--output") and value == "/dev/null"):
            index += 2
        elif arg.startswith(("http://", "https://")):
            urls += 1
            index += 1
        else:
            return f"curl option {arg!r} is not allowed (it could send data or write files)"
    return None if urls == 1 else "curl needs exactly one http(s) URL"


_DMESG = _all_of(
    _without(
        "-c",
        "-C",
        "--clear",
        "--read-clear",
        "-D",
        "-E",
        "--console-off",
        "--console-on",
        "-n",
        "--console-level",
        reason="changes the kernel log",
    ),
    _without("-w", "-W", "--follow", "--follow-new", reason="never ends"),
    _without("-F", "--file", "-K", "--kmsg-file", reason="reads another file"),
)

_DATE_OPTIONS = re.compile(r"-u|--utc|-R|--rfc-email|-I\w*|--iso-8601(=\w+)?|\+.*")


def _date(args: Sequence[str]) -> str | None:
    # `date -s ...` and `date 010203042026` set the clock.
    setting = next((arg for arg in args if not _DATE_OPTIONS.fullmatch(arg)), None)
    return f"'{setting}' could set the clock" if setting is not None else None


_HOSTNAME_OPTIONS = re.compile(
    r"-[fsdiIA]|--(fqdn|long|short|domain|ip-address|all-ip-addresses|all-fqdns)"
)


def _hostname(args: Sequence[str]) -> str | None:
    # `hostname web-1` and `hostname -F file` rename the host.
    setting = next((arg for arg in args if not _HOSTNAME_OPTIONS.fullmatch(arg)), None)
    return f"'{setting}' could rename the host" if setting is not None else None


def _getent(args: Sequence[str]) -> str | None:
    shadow = next((arg for arg in args if arg in ("shadow", "gshadow")), None)
    return f"{shadow} holds password hashes" if shadow else None


_LINE_COUNTS = frozenset({"-n", "-c", "--lines", "--bytes"})
_FILE_LIST = _without("--files0-from", reason="reads another file")
# No option here takes a separate value, so every other word is the pattern or a file.
_GREP_FLAGS = re.compile(r"-[cEFGHhiLlnoPqsvwx]+|-[ABCm]\d+|--color(=\w+)?")
_GREP_FILES = _reads(pattern_first=True)


def _grep(args: Sequence[str]) -> str | None:
    unknown = next(
        (arg for arg in args if arg.startswith("-") and not _GREP_FLAGS.fullmatch(arg)), None
    )
    return f"option {unknown} is not supported here" if unknown else _GREP_FILES(args)


def _top(args: Sequence[str]) -> str | None:
    batch = any(re.fullmatch(r"-b(n\d*)?", arg) for arg in args)
    count = any(re.fullmatch(r"-b?n\d*", arg) for arg in args)
    return None if batch and count else "top needs -b -n 1 (batch mode), or it never ends"


def _ping(args: Sequence[str]) -> str | None:
    if any(re.fullmatch(r"-[A-Za-z]*f", arg) for arg in args):
        return "-f floods the network"
    counted = any(re.fullmatch(r"-c\d*", arg) for arg in args)
    return None if counted else "ping needs -c, or it never ends"


PROGRAMS: dict[str, Check] = {
    "docker": _docker,
    "systemctl": _SYSTEMCTL,
    "journalctl": _JOURNALCTL,
    "kubectl": _KUBECTL,
    "ip": _ip,
    "curl": _curl,
    "dmesg": _DMESG,
    "date": _date,
    "hostname": _hostname,
    "getent": _getent,
    "top": _top,
    "ping": _ping,
    "cat": _reads(),
    "head": _reads(_LINE_COUNTS),
    "tail": _all_of(_FOLLOW, _reads(_LINE_COUNTS)),
    "grep": _grep,
    "wc": _FILE_LIST,
    "du": _FILE_LIST,
    "ss": _all_of(
        _without("-K", "--kill", reason="closes connections"),
        _without("-D", "--diag", "-F", "--filter", reason="reads or writes a file"),
        _without("-E", "--events", reason="never ends"),
    ),
    "dig": _without("-f", "-k", reason="reads a file"),
    "pidstat": _without("-e", reason="runs a program"),
    "sar": _without("-o", reason="writes a file"),
    "findmnt": _without("-F", "--tab-file", "-p", "--poll", reason="is not a plain listing"),
    **dict.fromkeys(
        (
            "df",
            "free",
            "uptime",
            "uname",
            "who",
            "w",
            "id",
            "last",
            "ps",
            "pgrep",
            "vmstat",
            "iostat",
            "mpstat",
            "lsblk",
            "lscpu",
            "nproc",
            "lsof",
            "netstat",
            "nslookup",
            "host",
            "traceroute",
            "tracepath",
            "stat",
            "ls",
        ),
        _any_args,
    ),
    # Plain listing only: with arguments, mount mounts.
    "mount": _no_args,
}


def _tokens(command: str) -> tuple[list[str], str | None]:
    """The command's words, or why it is not a single plain command."""
    if len(command) > MAX_LENGTH:
        return [], f"longer than {MAX_LENGTH} characters"
    if _SHELL_SYNTAX.search(command):
        return [], "uses shell syntax (pipes, redirection, chaining, substitution or variables)"
    try:
        tokens = shlex.split(command)
    except ValueError:
        return [], "cannot be parsed as a single command"
    return tokens, None if tokens else "is empty"


def _program_reason(program: str, args: Sequence[str]) -> str | None:
    if program in _ELEVATION:
        return f"{program} runs with elevated privileges"
    check = PROGRAMS.get(program)
    if check is None:
        return f"{program} is not an allowed read-only diagnostic"
    if any(arg in ("-exec", "--exec", "-delete") for arg in args):
        return "runs or deletes something"
    reason = check(args)
    return f"{program}: {reason}" if reason else None


def rejection_reason(command: str) -> str | None:
    """None if the command may be shown; otherwise why not."""
    tokens, problem = _tokens(command)
    if problem is not None:
        return problem
    directory, program = posixpath.split(tokens[0])
    if directory and directory not in _PROGRAM_DIRECTORIES:
        return f"{tokens[0]} is not a system program"
    return _program_reason(program, tokens[1:])


WITHHELD = "[command withheld]"
_BACKTICKED = re.compile(r"`([^`]+)`")
# Commands a model may write into its prose: a download that is run, elevation, and
# programs that change something. Each runs to the end of its sentence.
_PROSE_COMMANDS = re.compile(
    r"(?:\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?\w+"
    r"|\b(?:sudo|doas|pkexec)\s+\S+"
    r"|\brm\s+-\w+|\bdd\s+if=|\bmkfs\b|\bchmod\s+[-+\w]+\s+/|\bchown\s+\S+\s+/"
    r"|\biptables\s+-|\b(?:ba)?sh\s+(?:-c|<)"
    r"|\bdocker\s+(?:compose\s+)?(?:rm|rmi|kill|exec|run|down|system\s+prune)\b"
    r"|\bkubectl\s+(?:delete|exec|apply|patch|edit)\b"
    r"|\bsystemctl\s+(?:stop|disable|mask)\b)"
    r"(?:[^\n.;]|\.(?=\S))*",
    re.IGNORECASE,
)


def withhold_commands(text: str) -> tuple[str, int]:
    """Prose with the commands that would not pass the allowlist taken out, and how many.

    The analysis' free text (summary, cause, next steps) is not a command list, but a
    manipulated model can put one there. This is a net, not a proof: prose can describe an
    action in words no pattern knows, so the message still labels it as the model's own.
    """
    withheld = 0

    def in_backticks(match: re.Match[str]) -> str:
        nonlocal withheld
        snippet = match[1].strip()
        # One word is a name (`checkout`), not a command.
        if " " not in snippet or rejection_reason(snippet) is None:
            return match[0]
        withheld += 1
        return WITHHELD

    text = _BACKTICKED.sub(in_backticks, text)
    text, bare = _PROSE_COMMANDS.subn(WITHHELD, text)
    return text, withheld + bare
