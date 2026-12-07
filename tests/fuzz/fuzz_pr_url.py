# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz the routing of the CLI ``target`` argument and PR URL parsing.

Both functions receive the same string, which comes from the command
line and so is not under the tool's control.

``parse_target`` documents that it returns ``(type, value)`` where "type
is "org" or "pr"" and "value is organization name for "org", or PR URL
for "pr"". Its security comment adds that a substring host check "is
unsafe because a host like ``github.com.evil.example`` would also match,
so parse the URL and compare the hostname against an explicit allowlist
of the GitHub web hosts".

``extract_pr_info_from_url`` documents that it returns "Tuple of
(owner, repo, pr_number) or None if invalid" for a URL of the form
``https://github.com/OWNER/REPO/pull(s)/NUMBER``.

Contract checked, for any input:

* neither function raises;
* ``parse_target`` returns a kind of exactly ``"org"`` or ``"pr"``;
* a ``"pr"`` value is the input without trailing slashes;
* an input routes as ``"pr"`` exactly when it holds ``/pull/`` or
  ``/pulls/`` once trailing slashes are stripped, or is a GitHub URL
  whose path's third nonempty segment is ``pull`` or ``pulls``,
  whether or not a valid number follows; so
  ``.../o/r/pull/not-a-number``, ``.../o/r/pull?tab=files``, the
  branch URL ``.../o/r/tree/pull/?tab=files``,
  ``.../o/r?next=/pull/1`` and ``https://example.com/o/r/pull/1``
  route as PRs, which the CLI refuses rather than scan an
  organization, while ``https://github.com/pull`` and the branch URL
  ``.../o/r/tree/pull`` route as organizations; a target is a URL with
  a scheme only when it starts with one and ``//``, as ``urlsplit``
  reads it, so ``github.com/o/r/pull?return=https://x`` is the GitHub
  URL its host names and routes as a PR;
* an input of the documented PR URL form, with that form in its URL
  path, an owner and repository of the characters GitHub allows in
  names (ASCII letters, digits, ``.``, ``_`` and ``-``, though no
  ``.`` in the owner, as GitHub allows dots in repository names alone),
  a repository other than the dot segment ``.`` or ``..``, which
  GitHub refuses, and nothing but slashes after the number until any
  query or fragment, routes as ``"pr"``, however many digits the
  number has;
* an ``"org"`` value differs from the stripped input only when it is
  such a GitHub URL, and is then the first path segment, which must
  appear in the input after a ``/``;
* ``extract_pr_info_from_url`` returns exactly the owner, repository
  and number that a separate string-based reading of the documented
  URL form gives, or ``None`` when the input does not have that form,
  its form is not in the URL path, as in ``.../o/r?next=/pull/1`` or
  ``.../o/r#/pull/1``, where a ``?`` or ``#`` before the number ends
  the path, its number is too long for ``int``
  (``sys.get_int_max_str_digits``), or its number is past GraphQL's
  32-bit ``Int``, which the CLI sends it as. A query or fragment
  after the number, as in ``.../pull/1?tab=files``, leaves the form
  intact. When anything other than slashes follows the number before
  any ``?`` or ``#``, as in ``.../pull/1@x``, the owner or
  repository holds a character no GitHub name can, such as
  whitespace or a lone surrogate, the
  owner holds a dot, as in ``.../team.example/r/pull/1``, the
  repository is a dot segment, as in ``.../o/../pull/1``, or the
  number is 0, which GitHub gives no pull request, the URL may be
  accepted or refused: either ``None`` or that same reading holds;
* when ``extract_pr_info_from_url`` refuses the input,
  ``process_single_pr``, the path the CLI routes a ``"pr"`` target to,
  ends with exit status 1 before it builds an HTTP client or awaits
  anything, and its whole output, written by the CLI's console class
  to a strict UTF-8 stream, is exactly the lines it prints for an
  invalid PR URL, with no error report or traceback after them. They
  name the target with the user information of each URL authority in
  it as ``[REDACTED]``, so no password or token before a host is
  shown, and otherwise as it reads: markup and emoji codes in it are text,
  and each character Unicode classes as other or separator, bar the
  ASCII space, appears as its Python escape (``\\udcff`` for the lone
  surrogate an undecodable byte in an argument decodes to, ``\\t`` for
  a tab), so nothing in the target can stop the stream, restyle the
  line or act on the terminal.

``main`` pins ``int``'s digit limit to CPython's default, so a fuzz run
or replay gives the same verdict whatever ``PYTHONINTMAXSTRDIGITS`` is.

Run ``python tests/fuzz/fuzz_pr_url.py`` from the repository root to
fuzz from the seeds, or pass files to replay them.
"""

from __future__ import annotations

import io
from itertools import takewhile
import os
from pathlib import Path
import string
import sys
from typing import NoReturn
import unicodedata
from urllib.parse import urlparse

_ROOT = Path(__file__).resolve().parents[2]
for _path in (_ROOT / "src", _ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import httpx  # noqa: E402
from rich.console import Console  # noqa: E402
import typer  # noqa: E402

from pull_request_fixer import cli  # noqa: E402
from pull_request_fixer.cli import (  # noqa: E402
    extract_pr_info_from_url,
    parse_target,
)
from pull_request_fixer.git_config import GitConfigMode  # noqa: E402
from pull_request_fixer.models import FixOptions  # noqa: E402
from tests.fuzz._runner import decode, fuzz  # noqa: E402

GITHUB_HOSTS = ("github.com", "www.github.com")
PR_URL_PREFIXES = ("https://github.com/", "http://github.com/")
NAME_CHARS = frozenset(string.ascii_letters + string.digits + "._-")
# Path dot segments, which GitHub refuses as a repository name. No owner
# name holds a dot at all.
DOT_SEGMENTS = (".", "..")
# GraphQL's Int, the type of the pullRequest number the CLI queries.
GRAPHQL_INT_MAX = 2**31 - 1
# urlsplit deletes these anywhere in a URL before splitting it.
URL_STRIPPED_CHARS = {ord("\t"): None, ord("\n"): None, ord("\r"): None}
# urlsplit strips these, the C0 controls and space, from a URL's start.
URL_LEADING_CHARS = "".join(map(chr, range(0x21)))
SCHEME_CHARS = frozenset(string.ascii_letters + string.digits + "+-.")
# Columns the widest escape of one character, \Uxxxxxxxx, takes.
ESCAPE_WIDTH = 10
# Columns for the text a diagnostic line holds besides the target.
LABEL_WIDTH = 64
SHORT_ESCAPES = {"\t": "\\t", "\n": "\\n", "\r": "\\r"}
SINGLE_PR_OPTIONS = FixOptions(
    fix_title=True,
    fix_body=False,
    fix_files=False,
    file_pattern=None,
    search_pattern=None,
    replacement="",
    remove_lines=False,
    context_start=None,
    context_end=None,
    pr_content_only=False,
    dry_run=False,
    show_diff=False,
    quiet=False,
    git_config_mode=GitConfigMode.USER_INHERIT,
    update_method="git",
)

SEEDS: tuple[bytes, ...] = (
    b"myorg",
    b"https://github.com/myorg",
    b"https://github.com/myorg/",
    b"https://www.GitHub.com/myorg/repo",
    b"github.com/myorg",
    b"http://github.com/owner/repo/pull/123",
    b"https://github.com/owner/repo/pull/123",
    b"https://github.com/owner/repo/pulls/7/",
    b"https://github.com/owner/repo/pull/0042/files",
    b"https://github.com/o/r/pull/1@x",
    b"https://github.com/o/r/pull/1/../../y",
    b"https://github.com/o/r/pull/\xd9\xa1\xd9\xa2",
    b"https://github.com/o/r/issues/5",
    b"https://GITHUB.com/o/r/pull/5",
    b"https://github.com.evil.example/evilorg",
    b"https://evil.example/github.com/evilorg",
    b"https://github.com@evil.example/evilorg",
    b"https://evil.example@github.com/realorg",
    b"https://github.com:443/myorg",
    b"https://github.com/my\norg",
    b"ftp://github.com/myorg",
    b"https://github.com//",
    b"http://[x",
    b"github.com/[",
    b"https://github.com\xef\xbc\x83/x",
    b"https://github.com/o/r/pull/" + b"9" * 4300,
    b"https://github.com/o/r/pull/" + b"1" * 4301,
    b"https://github.com/o\xed\xa0\x80/r/pull/3",
    b"https://github.com/o/r?next=/pull/1",
    b"https://github.com/o/r#/pull/1",
    b"https://github.com/o r/r/pull/4",
    b"https://github.com/o/../pull/1",
    b"https://github.com/./r/pull/2",
    b"https://github.com/o/r/pull/2147483647",
    b"https://github.com/o/r/pull/2147483648",
    b"https://github.com/o/r/pull/0",
    b"https://github.com/o/r/pulls/000/",
    b"https://github.com/o/r/pull/x\xed\xb3\xbf",
    b"https://github.com/o/r/pull/[/x]",
    b"https://github.com/o/r/pull/[b]x[/b] :thumbs_up:\t\x1b[0m"
    b"\xe2\x80\xa8\xf0\x9f\x98\x80\xf3\xa0\x80\x81\xc2\x85\xc2\xa0",
    b"https://github.com/team.example/r/pull/5",
    b"https://github.com/o/team.example/pull/6",
    b"https://github.com/o/r/pull/",
    b"https://github.com/o/r/pulls",
    b"https://github.com/o/r/pull?tab=files",
    b"https://github.com/o/r/pulls#x",
    b"https://github.com/pull",
    b"https://u:s3cret@github.com/o/r/pull/x",
    b"git:ghp_s3cret@github.com/o/r/pulls/",
    b"x https:/\t/a@b:c\n@github.com?q=@/pull/1#@ //@",
    b"https://github.com/o/r/tree/pull",
    b"https://github.com/o/r/pull/?tab=files",
    b"github.com/o/r/pull?return=https://example.com",
    b"https://github.com/o/r/tree/pull/?tab=files",
    b"https://github.com/o/r/pull/not-a-number",
    b" \tHT\ntps:/\t/github.com/o",
    b"https://example.com/o/r/pull/1",
)


def _pr_path(pr_url: str) -> tuple[tuple[str, str, str] | None, bool]:
    """Read the documented PR URL form, its number optional.

    String operations alone read it. Return the owner, repository and
    the number's digits, empty when the path stops after ``pull`` or
    ``pulls``, or ``None``, and whether the input is out of the strict
    form: anything other than slashes follows the number before the
    first ``?`` or ``#``, which starts a query or fragment, the owner
    or repository holds a character no GitHub name can, the owner
    holds a dot, or the repository is a dot segment. The reading is
    ``None`` when a ``?`` or ``#`` in the owner or repository ends the
    URL path before ``pull``, so the form sits in the query or
    fragment.
    """
    prefix = next((p for p in PR_URL_PREFIXES if pr_url.startswith(p)), None)
    if prefix is None:
        return None, False
    parts = pr_url[len(prefix) :].split("/", 3)
    if len(parts) < 3:
        return None, False
    owner, repo, kind = parts[:3]
    tail = parts[3] if len(parts) == 4 else ""
    if not owner or not repo or kind not in ("pull", "pulls"):
        return None, False
    if "?" in owner + repo or "#" in owner + repo:
        return None, False
    # re's \d matches exactly the characters str.isdecimal accepts.
    digits = "".join(takewhile(str.isdecimal, tail))
    # A query or fragment after the number keeps the strict form.
    path_suffix = tail[len(digits) :].split("?", 1)[0].split("#", 1)[0]
    loose = (
        bool(path_suffix.strip("/"))
        or not NAME_CHARS.issuperset(owner + repo)
        or "." in owner
        or repo in DOT_SEGMENTS
    )
    return (owner, repo, digits), loose


def _pr_form(pr_url: str) -> tuple[tuple[str, str, str] | None, bool]:
    """Read the documented PR URL form, as ``_pr_path`` does.

    The reading is ``None``, and the input not loose, when no number
    follows ``pull`` or ``pulls``.
    """
    form, loose = _pr_path(pr_url)
    if form is None or not form[2]:
        return None, False
    return form, loose


def _expected_pr_info(
    pr_url: str,
) -> tuple[tuple[str, str, int] | None, bool]:
    """Return the reading of ``_pr_form`` with its number converted.

    The reading is ``None`` when the number has more digits than
    ``int`` converts, or is past ``GRAPHQL_INT_MAX``; the flag is
    ``_pr_form``'s.
    """
    form, loose = _pr_form(pr_url)
    if form is None:
        return None, loose
    owner, repo, digits = form
    limit = sys.get_int_max_str_digits()
    if limit and len(digits) > limit:
        return None, loose
    number = int(digits)
    if number > GRAPHQL_INT_MAX:
        return None, loose
    return (owner, repo, number), loose


def _absolute_url(target: str) -> str | None:
    """Return ``target`` as ``urlsplit`` reads it, if it has a scheme.

    String operations alone read it: ``urlsplit`` strips leading C0
    controls and spaces and deletes tabs and line breaks, though
    CPython before 3.11.4 does not strip, and a scheme then starts with
    an ASCII letter and runs to the first ``:``, with ``//`` after it.
    A ``://`` later on, as in a query, makes no scheme, and the result
    is None.
    """
    cleaned = target.lstrip(URL_LEADING_CHARS).translate(URL_STRIPPED_CHARS)
    scheme, colon, rest = cleaned.partition(":")
    has_scheme = (
        colon
        and scheme[:1].isascii()
        and scheme[:1].isalpha()
        and SCHEME_CHARS.issuperset(scheme)
        and rest.startswith("//")
    )
    return cleaned if has_scheme else None


def _github_path(stripped: str) -> str | None:
    """Return the path of a GitHub web URL, else None.

    A URL with a scheme is parsed as cleaned, so every supported Python
    reads the same host. A target without one, such as
    ``github.com/org``, is read as a network-path reference.
    """
    parse_input = _absolute_url(stripped) or f"//{stripped}"
    try:
        parsed = urlparse(parse_input)
        hostname = parsed.hostname
    except ValueError:
        # urlparse refuses the netloc, so this is no GitHub URL.
        return None
    if hostname not in GITHUB_HOSTS:
        return None
    return parsed.path


def _github_pr_route(stripped: str) -> bool | None:
    """Return whether a GitHub URL's path is on the PR route, else None.

    Its third nonempty segment must be ``pull`` or ``pulls``; what
    follows, a number or not, does not matter. A branch path such as
    ``.../o/r/tree/pull``, a query and a fragment do not count. Inputs
    that are no GitHub URL give None.
    """
    path = _github_path(stripped)
    if path is None:
        return None
    segments = [segment for segment in path.split("/") if segment]
    return len(segments) >= 3 and segments[2] in ("pull", "pulls")


def _github_org(stripped: str) -> str | None:
    """Return the first path segment of a GitHub web URL, else None."""
    path = _github_path(stripped)
    if path is None:
        return None
    org = path.lstrip("/").partition("/")[0]
    cleaned = stripped.translate(URL_STRIPPED_CHARS)
    if not org or f"/{org}" not in cleaned:
        return None
    return org


def verify_parse_target(target: str, result: object) -> None:
    """Raise AssertionError if ``result`` breaks parse_target's contract."""
    if type(result) is not tuple or len(result) != 2:
        raise AssertionError(f"{result!r} is not a (kind, value) tuple")
    kind, value = result
    if type(kind) is not str or kind not in ("org", "pr"):
        raise AssertionError(f"kind {kind!r} is neither 'org' nor 'pr'")
    if type(value) is not str:
        raise AssertionError(f"value {value!r} is not a string")
    stripped = target.rstrip("/")
    # Both directions count: a PR target routed as an org starts a scan
    # of every pull request in it instead of a refusal.
    is_pr = (
        "/pull/" in stripped
        or "/pulls/" in stripped
        or bool(_github_pr_route(stripped))
    )
    if is_pr != (kind == "pr"):
        raise AssertionError(f"{target!r} routed as {kind!r}")
    # Routing reads the path alone, so a number too long for int, or no
    # number at all, still makes a PR URL here.
    form, loose = _pr_path(target)
    if form is not None and not loose and kind != "pr":
        raise AssertionError(f"PR URL {target!r} routed as {kind!r}")
    org = None if kind == "pr" else _github_org(stripped)
    expected = org or stripped
    if value != expected:
        raise AssertionError(
            f"{target!r} gave {kind!r} value {value!r}, not {expected!r}"
        )


def verify_extract(pr_url: str, result: tuple[str, str, int] | None) -> None:
    """Raise AssertionError if ``result`` is not the documented reading."""
    expected, loose = _expected_pr_info(pr_url)
    # GitHub numbers pull requests from 1, so none has the number 0.
    no_pr = expected is not None and expected[2] == 0
    if result is None and (loose or no_pr):
        # Whether such an input is refused is left open.
        return
    if expected is None or result is None:
        if result is not expected:
            raise AssertionError(f"{pr_url!r}: got {result!r}, not {expected}")
        return
    if [type(item) for item in result] != [str, str, int] or (
        result != expected
    ):
        raise AssertionError(f"{pr_url!r}: got {result!r}, not {expected!r}")


def escaped(text: str) -> str:
    """Return ``text`` with its non-printing characters escaped.

    Those are the characters Unicode classes as other or separator, bar
    the ASCII space; each becomes its Python escape. The test uses
    ``unicodedata`` and its own spelling, not ``str.isprintable`` or
    ``ascii``.
    """
    parts = []
    for char in text:
        if char == " " or unicodedata.category(char)[0] not in "CZ":
            parts.append(char)
        elif char in SHORT_ESCAPES:
            parts.append(SHORT_ESCAPES[char])
        else:
            code = ord(char)
            letter, width = (
                ("x", 2)
                if code < 0x100
                else ("u", 4)
                if code < 0x10000
                else ("U", 8)
            )
            parts.append(f"\\{letter}{code:0{width}x}")
    return "".join(parts)


def masked(text: str) -> str:
    """Return ``text`` with each URL authority's user information hidden.

    An authority starts the text and starts after each pair of slashes,
    with any tabs and line breaks between them, which ``urlsplit``
    deletes. It runs to the next ``/``, ``?`` or ``#``. When it holds
    ``@``, all of it before its last ``@`` becomes ``[REDACTED]``. The
    test uses string operations alone, not ``re`` or ``urlsplit``.
    """
    starts = [0]
    previous = ""
    for index, char in enumerate(text):
        if char == "/" and previous == "/":
            starts.append(index + 1)
        if char not in "\t\n\r":
            previous = char
    pieces = []
    done = 0
    for start in starts:
        end = start
        while end < len(text) and text[end] not in "/?#":
            end += 1
        at = text.rfind("@", start, end)
        if at >= 0:
            pieces += [text[done:start], "[REDACTED]"]
            done = at
    pieces.append(text[done:])
    return "".join(pieces)


def expected_diagnostic(pr_url: str) -> str:
    """Return the lines the CLI prints for ``pr_url`` as an invalid URL."""
    shown = escaped(masked(pr_url))
    return (
        f"\U0001f50d Processing PR: {shown}\n"
        "\U0001f527 Will fix: title\n"
        "\n"
        f"Error: Invalid PR URL: {shown}\n"
    )


def invalid_url_output(pr_url: str) -> tuple[object, str]:
    """Run the CLI's single-PR path on ``pr_url``; return its exit and output.

    The CLI's console is swapped for one of the same class writing to a
    strict UTF-8 stream, with no colour and no terminal environment, so
    the output depends on the input alone. It is wide enough for the
    target with every character escaped, so rich folds no line. Refusing
    the URL needs no I/O: building an ``httpx.AsyncClient``, which can
    read certificate files and settings, is blocked and fails here, and
    the coroutine is stepped once, with no event loop, so one that
    waits on anything else fails too instead of reaching the network.
    """
    attempts: list[object] = []

    def blocked_client(*args: object, **kwargs: object) -> NoReturn:
        attempts.append((args, kwargs))
        raise RuntimeError("HTTP client built for an invalid PR URL")

    buffer = io.BytesIO()
    stream = io.TextIOWrapper(
        buffer, encoding="utf-8", errors="strict", newline=""
    )
    strict = Console(
        file=stream,
        width=ESCAPE_WIDTH * len(pr_url) + LABEL_WIDTH,
        color_system=None,
        force_terminal=False,
        force_jupyter=False,
        force_interactive=False,
        legacy_windows=False,
        _environ={},
    )
    production = cli.console
    production_client = httpx.AsyncClient
    cli.console = strict
    httpx.AsyncClient = blocked_client  # type: ignore[assignment,misc]
    coroutine = cli.process_single_pr(
        pr_url,
        "token",
        SINGLE_PR_OPTIONS,
        blocked_only=True,
        bot_identity=False,
        disable_signing=False,
    )
    try:
        coroutine.send(None)
    except typer.Exit as exit_:
        code: object = exit_.exit_code
    except StopIteration:
        raise AssertionError("invalid PR URL processed without error") from None
    else:
        coroutine.close()
        raise AssertionError("invalid PR URL awaited I/O before refusal")
    finally:
        cli.console = production
        httpx.AsyncClient = production_client  # type: ignore[misc]
    if attempts:
        raise AssertionError("invalid PR URL built an HTTP client")
    stream.flush()
    return code, buffer.getvalue().decode("utf-8")


def verify_diagnostic(pr_url: str, code: object, output: str) -> None:
    """Raise AssertionError unless the CLI refused ``pr_url`` as documented."""
    if type(code) is not int or code != 1:
        raise AssertionError(f"invalid PR URL exited with {code!r}, not 1")
    expected = expected_diagnostic(pr_url)
    if output != expected:
        at = len(os.path.commonprefix([output, expected]))
        raise AssertionError(
            f"invalid PR URL diagnostic differs at {at}:"
            f" {output[at : at + 40]!r}, not {expected[at : at + 40]!r}"
        )


def check(data: bytes) -> None:
    """Run one fuzz input through both functions and their oracles."""
    target = decode(data)
    verify_parse_target(target, parse_target(target))
    info = extract_pr_info_from_url(target)
    verify_extract(target, info)
    if info is None:
        verify_diagnostic(target, *invalid_url_output(target))


def pin_digit_limit() -> int:
    """Pin int()'s digit limit to CPython's default; return the old one.

    The verdict on a long PR number depends on this limit, which
    ``PYTHONINTMAXSTRDIGITS`` or ``-X int_max_str_digits`` can change,
    so every entry point that checks seeds pins it first.
    """
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(sys.int_info.default_max_str_digits)
    return previous


def main() -> None:
    """Fuzz with Atheris; see the module docstring for usage."""
    import atheris

    pin_digit_limit()

    def start(args: list[str]) -> None:
        atheris.instrument_all()
        atheris.Setup(args, check)
        atheris.Fuzz()

    sys.exit(fuzz(sys.argv, SEEDS, start))


if __name__ == "__main__":
    main()
