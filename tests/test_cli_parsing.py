# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Regression tests for the CLI's target and PR URL parsing."""

from __future__ import annotations

import asyncio
import io
import sys
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch
from urllib.parse import urlparse

import httpx
import pytest
from rich.console import Console
import typer
from typer.testing import CliRunner

from pull_request_fixer.cli import (
    extract_pr_info_from_url,
    main,
    parse_commit_message,
    parse_target,
    process_single_pr,
)
from pull_request_fixer.git_config import GitConfigMode
from pull_request_fixer.models import FixOptions
from pull_request_fixer.pr_file_fixer import parse_pr_url

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.mark.parametrize(
    "target",
    [
        "http://[x",
        "github.com]",
        "https://github.com\uff03/x",
    ],
)
def test_parse_target_unparsable_netloc_is_org(target: str) -> None:
    """A target urlparse refuses is no GitHub URL, so it routes as org."""
    assert parse_target(target) == ("org", target)


def test_parse_target_bracketed_host_still_parses() -> None:
    """A well-formed IPv6 host is parsed and is not a GitHub host."""
    target = "https://[::1]/myorg"
    assert parse_target(target) == ("org", target)


@pytest.mark.parametrize(
    "target",
    [
        "https://github.com/o/r/pull/",
        "https://github.com/o/r/pull",
        "https://github.com/o/r/pulls//",
        "https://github.com/o/r/pull?tab=files",
        "https://github.com/o/r/pull/?tab=files",
        "https://www.github.com/o/r/pulls#x",
        "https://github.com/o/r/pull/not-a-number",
        "github.com/o/r/pull?return=https://example.com",
        "https://github.com/o/r/tree/pull/?tab=files",
        "https://github.com/o/r?next=/pull/1",
        "https://github.com/o/r#/pull/1",
        "https://example.com/o/r/pull/1",
    ],
)
def test_parse_target_pr_url_without_number_is_pr(target: str) -> None:
    """A PR URL whose number is lost or malformed names no org to scan.

    A "://" in the query is no scheme, so the host still counts, and a
    "/pull/" anywhere marks a PR URL, as it always has.
    """
    assert parse_target(target) == ("pr", target.rstrip("/"))


@pytest.mark.parametrize(
    ("target", "org"),
    [
        ("https://github.com/pull", "pull"),
        ("https://github.com/pulls/", "pulls"),
        ("https://github.com/o/pull", "o"),
        ("https://github.com/o?x=/pull", "o"),
        ("https://github.com/o#/r/pull", "o"),
        ("https://github.com/o/r/tree/pull", "o"),
        ("https://github.com/o/r/tree/pulls/", "o"),
        ("github.com/o?u=https://example.com", "o"),
        (" \tHT\ntps:/\t/github.com/o", "o"),
    ],
)
def test_parse_target_pull_outside_pr_path_is_org(
    target: str, org: str
) -> None:
    """Without "/pull/", only a GitHub path's third segment makes a PR."""
    assert parse_target(target) == ("org", org)


def test_target_url_is_parsed_as_cleaned() -> None:
    """A URL is parsed without the blanks CPython 3.11.3 would keep.

    That version's urlparse reads " https://github.com/o" as a path, so
    passing the target as given makes its routing depend on Python.
    """
    with patch("pull_request_fixer.cli.urlparse", wraps=urlparse) as parse:
        assert parse_target(" \thttps://github.com/o\n/r") == ("org", "o")
    parse.assert_called_once_with("https://github.com/o/r")


def _invoke(*args: str) -> int:
    """Run the CLI as its entry point, typer.run(main), does.

    GITHUB_TOKEN is unset, so only a token in ``args`` reaches it.
    """
    app = typer.Typer(add_completion=False)
    app.command()(main)
    result = CliRunner().invoke(app, list(args), env={"GITHUB_TOKEN": None})
    exit_code: int = result.exit_code
    return exit_code


TOKEN_ARGS = [
    pytest.param(("-t", "x"), id="token"),
    pytest.param((), id="no-token"),
]


@pytest.mark.parametrize("token_args", TOKEN_ARGS)
@pytest.mark.parametrize(
    ("target", "shown"),
    [("http://[x", "http://[x"), ("http://[x/[/b]\x1b", "http://[x/[/b]\\x1b")],
)
def test_unparsable_target_is_refused_before_scan(
    target: str, shown: str, token_args: tuple[str, ...]
) -> None:
    """A target urlparse refuses ends with status 1 and starts no scan.

    It is refused before the token check, so a missing token does not
    hide it.
    """
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=200, color_system=None)
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch(
            "pull_request_fixer.cli.scan_and_fix_organization",
            new_callable=AsyncMock,
        ) as scan,
    ):
        exit_code = _invoke(target, *token_args, "--fix-title")
    assert exit_code == 1
    scan.assert_not_called()
    stream.flush()
    lines = buffer.getvalue().decode("utf-8").splitlines()
    assert lines == [f"Error: Invalid target: {shown}"]


@pytest.mark.parametrize("token_args", TOKEN_ARGS)
@pytest.mark.parametrize(
    "target",
    [
        "https://github.com/o/r/pull/",
        "https://github.com/o/r/pulls",
        "https://github.com/o/r/pull?tab=files",
        "https://github.com/o/r/pull/not-a-number",
        "github.com/o/r/pull?return=https://example.com",
        "https://github.com/o/r/tree/pull/?tab=files",
    ],
)
def test_pr_url_without_number_is_refused_before_scan(
    target: str, token_args: tuple[str, ...]
) -> None:
    """A PR URL with no number is refused as one, with or without a token.

    It lost its trailing slash and was scanned as the organization "o".
    """
    shown = target.rstrip("/")
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=200, color_system=None)
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch(
            "pull_request_fixer.cli.scan_and_fix_organization",
            new_callable=AsyncMock,
        ) as scan,
        patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as send,
    ):
        exit_code = _invoke(target, *token_args, "--fix-title")
    assert exit_code == 1
    scan.assert_not_called()
    send.assert_not_awaited()
    stream.flush()
    lines = buffer.getvalue().decode("utf-8").splitlines()
    assert lines == [
        f"\U0001f50d Processing PR: {shown}",
        "\U0001f527 Will fix: title",
        "",
        f"Error: Invalid PR URL: {shown}",
    ]


@pytest.mark.parametrize("token_args", TOKEN_ARGS)
@pytest.mark.parametrize(
    ("target", "shown"),
    [
        (
            "https://u:s3cret@github.com/o/r/pull/x",
            "https://[REDACTED]@github.com/o/r/pull/x",
        ),
        (
            "git:ghp_s3cret@github.com/o/r/pulls/",
            "[REDACTED]@github.com/o/r/pulls",
        ),
    ],
)
def test_invalid_pr_url_hides_credentials(
    target: str, shown: str, token_args: tuple[str, ...]
) -> None:
    """An invalid PR URL is shown without the credentials before its host."""
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=200, color_system=None)
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as send,
    ):
        exit_code = _invoke(target, *token_args, "--fix-title")
    assert exit_code == 1
    send.assert_not_awaited()
    stream.flush()
    output = buffer.getvalue().decode("utf-8")
    assert "s3cret" not in output
    assert output.splitlines() == [
        f"\U0001f50d Processing PR: {shown}",
        "\U0001f527 Will fix: title",
        "",
        f"Error: Invalid PR URL: {shown}",
    ]


@pytest.mark.parametrize("target", ["myorg", "https://github.com/o/r/pull/1"])
def test_valid_target_still_needs_token(target: str) -> None:
    """A target that parses still requires a token."""
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=200, color_system=None)
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch(
            "pull_request_fixer.cli.scan_and_fix_organization",
            new_callable=AsyncMock,
        ) as scan,
        patch(
            "pull_request_fixer.cli.process_single_pr", new_callable=AsyncMock
        ) as single,
    ):
        exit_code = _invoke(target, "--fix-title")
    assert exit_code == 1
    scan.assert_not_called()
    single.assert_not_called()
    stream.flush()
    assert "GitHub token required" in buffer.getvalue().decode("utf-8")


@pytest.mark.parametrize(
    ("target", "org"),
    [
        ("myorg", "myorg"),
        ("https://github.com/pull", "pull"),
        ("https://github.com/o/r/tree/pull", "o"),
    ],
)
def test_org_target_still_scans(target: str, org: str) -> None:
    """An organization name that parses is scanned as before."""
    with patch(
        "pull_request_fixer.cli.scan_and_fix_organization",
        new_callable=AsyncMock,
    ) as scan:
        exit_code = _invoke(target, "-t", "x", "--fix-title")
    assert exit_code == 0
    assert scan.await_args is not None
    assert scan.await_args.kwargs["org"] == org


@pytest.fixture
def digit_limit() -> Iterator[int]:
    """Pin int()'s digit limit to CPython's default, then restore it."""
    previous = sys.get_int_max_str_digits()
    limit = sys.int_info.default_max_str_digits
    sys.set_int_max_str_digits(limit)
    yield limit
    sys.set_int_max_str_digits(previous)


@pytest.mark.parametrize("digit", ["1", "\u0661"])
def test_extract_pr_info_overlong_number_is_invalid(
    digit: str, digit_limit: int
) -> None:
    """A PR number too long for int() makes the URL invalid."""
    url = "https://github.com/o/r/pull/" + digit * (digit_limit + 1)
    assert extract_pr_info_from_url(url) is None


def test_extract_pr_info_number_at_digit_limit(digit_limit: int) -> None:
    """A PR number at int()'s digit limit is refused, not raised.

    It is past GraphQL's 32-bit Int, which the CLI sends it as, so the
    parser refuses it.
    """
    digits = "9" * digit_limit
    url = "https://github.com/o/r/pull/" + digits
    assert extract_pr_info_from_url(url) is None


def test_extract_pr_info_largest_graphql_int() -> None:
    """The largest PR number GraphQL's Int holds parses."""
    url = f"https://github.com/o/r/pull/{2**31 - 1}"
    assert extract_pr_info_from_url(url) == ("o", "r", 2**31 - 1)


def test_pr_url_parsers_refuse_number_past_graphql_int() -> None:
    """Both parsers refuse a PR number one past GraphQL's Int.

    The CLI sends the number as GraphQL's 32-bit Int, so no larger
    number names a pull request it can look up.
    """
    url = f"https://github.com/o/r/pull/{2**31}"
    assert extract_pr_info_from_url(url) is None
    assert parse_pr_url(url) is None


def test_pr_url_parsers_read_largest_graphql_int() -> None:
    """Both parsers still read the largest number GraphQL's Int holds."""
    url = f"https://github.com/o/r/pull/{2**31 - 1}"
    assert extract_pr_info_from_url(url) == ("o", "r", 2**31 - 1)
    assert parse_pr_url(url) == ("o", "r", 2**31 - 1)


@pytest.mark.parametrize("token_args", TOKEN_ARGS)
def test_cli_refuses_number_past_graphql_int(
    token_args: tuple[str, ...],
) -> None:
    """The CLI names such a URL invalid, with or without a token.

    With a token it reached the PR lookup and failed there; without
    one it asked for a token instead of naming the URL.
    """
    url = f"https://github.com/o/r/pull/{2**31}"
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=200, color_system=None)
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as send,
    ):
        exit_code = _invoke(url, *token_args, "--quiet", "--fix-title")
    assert exit_code == 1
    send.assert_not_awaited()
    stream.flush()
    lines = buffer.getvalue().decode("utf-8").splitlines()
    assert lines == [f"Error: Invalid PR URL: {url}"]


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/o/r?next=/pull/1",
        "https://github.com/o/r#/pull/1",
        "https://github.com/o?x/r/pull/1",
        "https://github.com/o#x/r/pulls/1",
    ],
)
def test_extract_pr_info_number_outside_path_is_invalid(url: str) -> None:
    """A PR number in the query or fragment names no pull request."""
    assert extract_pr_info_from_url(url) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/o/r/pull/1?tab=files",
        "https://github.com/o/r/pull/1#discussion",
    ],
)
def test_extract_pr_info_query_after_number_still_parses(url: str) -> None:
    """A query or fragment after a PR number in the path keeps it."""
    assert extract_pr_info_from_url(url) == ("o", "r", 1)


FIXER_REJECTS = [
    "https://github.com/o/r/pulls/1",
    "https://github.com/o/r?next=/pull/1",
]


@pytest.mark.parametrize("blocked_only", [True, False])
@pytest.mark.parametrize("quiet", [True, False])
@pytest.mark.parametrize("url", FIXER_REJECTS)
def test_file_fix_refuses_url_the_fixer_rejects(
    url: str, quiet: bool, blocked_only: bool
) -> None:
    """File fixing refuses, with status 1, a URL the fixer cannot take.

    The CLI reads /pulls/ URLs, but the file fixer takes /pull/ alone
    and reported a failure that exited 0, silent under --quiet. The
    refusal comes before any request: the blocked check once looked up
    the PR's state first, and exited 0 for a closed one.
    """
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=200, color_system=None)
    opts = FixOptions(
        fix_title=False,
        fix_body=False,
        fix_files=True,
        file_pattern="x",
        search_pattern="y",
        replacement="",
        remove_lines=False,
        context_start=None,
        context_end=None,
        pr_content_only=False,
        dry_run=True,
        show_diff=False,
        quiet=quiet,
        git_config_mode=GitConfigMode.USER_NO_SIGN,
        update_method="api",
    )
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as send,
        pytest.raises(typer.Exit) as exited,
    ):
        asyncio.run(
            process_single_pr(
                url,
                "token",
                opts,
                blocked_only=blocked_only,
                bot_identity=False,
                disable_signing=False,
            )
        )
    assert exited.value.exit_code == 1
    send.assert_not_awaited()
    stream.flush()
    lines = buffer.getvalue().decode("utf-8").splitlines()
    assert lines[-1] == f"Error: Invalid PR URL: {url}"
    assert len(lines) == 1 if quiet else lines[0].startswith("\U0001f50d")


@pytest.mark.parametrize("token_args", TOKEN_ARGS)
@pytest.mark.parametrize("url", FIXER_REJECTS)
def test_cli_file_fix_refuses_url_the_fixer_rejects(
    url: str, token_args: tuple[str, ...]
) -> None:
    """The CLI refuses such a URL alike, with or without a token.

    Without a token it asked for one instead of naming the URL.
    """
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=200, color_system=None)
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as send,
    ):
        exit_code = _invoke(
            url,
            *token_args,
            "--quiet",
            "--fix-files",
            "--file-pattern",
            "x",
            "--search-pattern",
            "y",
            "--remove-lines",
        )
    assert exit_code == 1
    send.assert_not_awaited()
    stream.flush()
    lines = buffer.getvalue().decode("utf-8").splitlines()
    assert lines == [f"Error: Invalid PR URL: {url}"]


@pytest.mark.parametrize("blocked_only", [True, False])
def test_invalid_url_diagnostic_on_strict_utf8_stream(
    blocked_only: bool,
) -> None:
    """An invalid PR URL is named as it reads, on a strict UTF-8 stream.

    A lone surrogate, from an undecodable argument byte, stopped the
    stream, and "[/x]" raised a markup error, so the CLI ended with a
    traceback instead of its diagnostic.
    """
    url = "https://github.com/o/r/pull/[/x]\udcff\x1b[2J:thumbs_up:"
    shown = "https://github.com/o/r/pull/[/x]\\udcff\\x1b[2J:thumbs_up:"
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=200, color_system=None)
    opts = FixOptions(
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
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as send,
        pytest.raises(typer.Exit),
    ):
        asyncio.run(
            process_single_pr(
                url,
                "token",
                opts,
                blocked_only=blocked_only,
                bot_identity=False,
                disable_signing=False,
            )
        )
    send.assert_not_awaited()
    stream.flush()
    lines = buffer.getvalue().decode("utf-8").splitlines()
    assert lines[0] == f"\U0001f50d Processing PR: {shown}"
    assert f"Error: Invalid PR URL: {shown}" in lines


@pytest.mark.parametrize("quiet", [True, False])
@pytest.mark.parametrize(
    ("suffix", "shown"), [("", ""), ("[/x]\udcff", "[/x]\\udcff")]
)
def test_file_fix_overlong_number_reports_invalid_url(
    suffix: str, shown: str, quiet: bool, digit_limit: int
) -> None:
    """File fixing without the blocked check refuses the URL with status 1.

    The fixer's own failure result exited 0, which --quiet left silent,
    and printed the target as rich markup. The refusal is the last line:
    the catch-all handler once added a traceback after it.
    """
    digits = "1" * (digit_limit + 1)
    url = f"https://github.com/o/r/pull/{digits}{suffix}"
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", errors="strict")
    strict = Console(file=stream, width=10 * len(url), color_system=None)
    opts = FixOptions(
        fix_title=False,
        fix_body=False,
        fix_files=True,
        file_pattern="x",
        search_pattern="y",
        replacement="",
        remove_lines=False,
        context_start=None,
        context_end=None,
        pr_content_only=False,
        dry_run=True,
        show_diff=False,
        quiet=quiet,
        git_config_mode=GitConfigMode.USER_NO_SIGN,
        update_method="api",
    )
    with (
        patch("pull_request_fixer.cli.console", strict),
        patch.object(httpx.AsyncClient, "send", new_callable=AsyncMock) as send,
        pytest.raises(typer.Exit) as exited,
    ):
        asyncio.run(
            process_single_pr(
                url,
                "token",
                opts,
                blocked_only=False,
                bot_identity=False,
                disable_signing=False,
            )
        )
    assert exited.value.exit_code == 1
    send.assert_not_awaited()
    stream.flush()
    lines = buffer.getvalue().decode("utf-8").splitlines()
    expected = f"Error: Invalid PR URL: https://github.com/o/r/pull/{digits}"
    assert lines[-1] == expected + shown
    assert len(lines) == 1 if quiet else lines[0].startswith("\U0001f50d")


def test_parse_commit_message_skips_blank_lines_linearly() -> None:
    """A long run of blank lines before the body is skipped quickly.

    Skipping a million of them one pop at a time took about a minute;
    the fuzz harnesses allow 10 seconds per input.
    """
    message = "S\n" + "\n" * 1_000_000 + "Body\n"
    started = time.perf_counter()
    assert parse_commit_message(message) == ("S", "Body")
    assert time.perf_counter() - started < 5
