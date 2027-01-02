"""Runs notesctl commands for MCP tools: in-process by default, or one subprocess per call with --isolate."""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from functools import partial
from pathlib import Path
from typing import Any

from .. import preferences
from ..input_io import load_user_json
from .attachments import check_run_path, staged_attachment
from .catalog import STAGED_FILE, ToolSpec, check_mcp_content
from .jsonrpc import INVALID_PARAMS, JsonRpcError
from .results import RESULT_BYTE_LIMIT, envelope, fit_export, fit_run_note

# notesctl_run policy: these commands never need the mcp.run-writes preference ...
READ_ALLOWLIST = frozenset(
    {
        "accounts", "attachments", "capabilities", "default-location", "doctor", "drawing", "export",
        "fetch-attachment", "folder-tree", "folders", "help", "links", "locked", "notes", "open", "paper",
        "pinned", "quick-notes", "recent", "search", "selection", "show", "smart-folders", "stats",
        "sync-status", "table", "tags", "transcribe", "trash", "url-handler",
    }
)
# ... except with these options, which write files, change notes, or drive Notes.app (argparse dest -> flag).
RUN_WRITE_OPTIONS = {
    "attachments": {"export_dir": "--export-dir"},
    "export": {"output": "--output", "assets_dir": "--assets-dir"},
    "open": {"launch": "--launch"},
    "paper": {"png_out": "--png", "from_svg": "--from-svg", "drawing_json": "--drawing-json"},
}
# Options that name a file or folder on this Mac. Even with mcp.run-writes on, it
# must sit inside the mcp.attach-roots folders. "-" (standard input) is not a path.
RUN_PATH_OPTIONS = {
    "attachments": {"export_dir": "--export-dir"},
    "export": {"output": "--output", "assets_dir": "--assets-dir", "template_file": "--template-file"},
    "paper": {
        "png_out": "--png", "from_svg": "--from-svg", "drawing_json": "--drawing-json", "analyze_svg": "--analyze-svg",
    },
}
# The path options above that name a folder, which may be an mcp.attach-roots folder itself.
_RUN_FOLDER_OPTIONS = frozenset({"export_dir", "assets_dir"})
# These are refused even when it is on, because dedicated tools or the terminal cover them,
# or because they run services, change setup, or read files (template save --file).
ALWAYS_DENIED_COMMANDS = frozenset(
    {
        "attach", "completion", "config", "delete", "edit", "mcp", "onboard", "paragraph-link", "permissions", "rmfolder",
        "smart-folder", "template", "workspace",
    }
)
ISOLATED_CALL_TIMEOUT = 600.0  # seconds; only --isolate can enforce a deadline
LONG_READ_TIMEOUT = 920.0  # just over the Capability Host's own 900-second limit for one command
# The installed runtime has no site-packages. Pin the same package the parent
# loaded, without importing a different notesctl from the caller's directory.
_ISOLATED_ENTRY = (
    "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
    "runpy.run_module('notesctl',run_name='__main__')"
)
# A long read must end with the server, even one that is killed and can't stop it:
# in an installed setup it would keep the Capability Host busy for up to 15 minutes.
# So it watches for a new parent process and then ends its own process group.
_LONG_READ_ENTRY = (
    "import os,signal,sys,threading,time; server=int(sys.argv.pop(1))\n"
    "def watch():\n"
    "    while os.getppid()==server: time.sleep(0.5)\n"
    "    os.killpg(0,signal.SIGKILL)\n"
    "threading.Thread(target=watch,daemon=True).start()\n"
) + _ISOLATED_ENTRY


def _parse_run_argv(argv: list[str]) -> argparse.Namespace | None:
    """Parse argv exactly as the CLI will, or return None when argparse would print and exit instead."""

    from notesctl.cli import shared_parser

    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            return shared_parser().parse_args(["--json", "--no-color", *_force_json(argv)])
    except SystemExit:
        return None


def _first_command(argv: list[str]) -> str | None:
    """Best-effort command for argv that argparse rejects, so a refused command is still named."""

    items = iter(_force_json(argv))
    for item in items:
        if item == "--format":
            next(items, None)  # the only global option that takes a value
        elif not item.startswith("-"):
            return item
    return None


def _is_set(value: Any) -> bool:
    """An option is present unless argparse left its default: None, or False for a flag. "" counts as set."""

    return value is not None and value is not False


def _check_run_content(args: argparse.Namespace, stdin_text: str) -> None:
    """Refuse compose JSON that would read a file or the clipboard, or write a rich link without mcp.rich-links.

    The JSON is decoded with the same parser compose uses, from the same
    sources: --blocks, or standard input when --file is "-" or neither is given.
    """

    documents = []
    if args.blocks is not None:
        documents.append(("--blocks", args.blocks))
    if args.file == "-" or (args.file is None and args.blocks is None):
        documents.append(("stdin", stdin_text))
    for label, text in documents:
        if label == "stdin" and not text.strip():
            continue
        try:
            value = load_user_json(text, label=f"compose {label}")
        except ValueError as exc:
            raise JsonRpcError(INVALID_PARAMS, str(exc)) from exc
        check_mcp_content(label, value)


def _validate_run_argv(argv: list[str], stdin_text: str = "") -> argparse.Namespace | None:
    """Refuse a notesctl_run call the MCP policy does not allow; return its parsed arguments to let it run."""

    args = _parse_run_argv(argv)
    command = args.command if args is not None else _first_command(argv)
    if command is None:
        if args is None:
            return  # `notesctl --help`, `--version`, or a usage error: notesctl prints and exits
        raise JsonRpcError(INVALID_PARAMS, "notesctl_run needs at least one command argument, for example [\"stats\"]")
    if command in ALWAYS_DENIED_COMMANDS:
        raise JsonRpcError(INVALID_PARAMS, f"notesctl_run refuses `notesctl {command}`")
    if command == "batch" and not getattr(args, "dry_run", False):
        raise JsonRpcError(INVALID_PARAMS, "notesctl_run refuses batch without --dry-run")
    if args is None:
        if command in READ_ALLOWLIST or preferences.get(preferences.MCP_RUN_WRITES):
            return  # argparse rejects this argv, so notesctl prints usage and runs nothing
        raise JsonRpcError(
            INVALID_PARAMS,
            f"notesctl_run allows only read-only commands unless the mcp.run-writes preference is on ({command})",
        )
    run_writes = bool(preferences.get(preferences.MCP_RUN_WRITES))
    if not run_writes:
        options = RUN_WRITE_OPTIONS.get(command, {})
        writes = [flag for dest, flag in options.items() if _is_set(getattr(args, dest, None))]
        if writes:
            raise JsonRpcError(
                INVALID_PARAMS,
                f"notesctl_run allows {command} {', '.join(writes)} only when the mcp.run-writes preference is on",
            )
        if command not in READ_ALLOWLIST:
            raise JsonRpcError(
                INVALID_PARAMS,
                f"notesctl_run allows only read-only commands unless the mcp.run-writes preference is on ({command})",
            )
        if command == "transcribe" and not args.stored:
            # Live recognition can hold the single worker for 10 minutes per recording.
            raise JsonRpcError(
                INVALID_PARAMS,
                "notesctl_run allows transcribe only with --stored; to make a new transcript, use notesctl_transcribe_audio",
            )
    # argparse keeps an option's last value, but the capability planners read the
    # first one, so a checked option must appear once.
    for flag in (*RUN_PATH_OPTIONS.get(command, {}).values(), "--file", "--blocks"):
        if sum(item == flag or item.startswith(f"{flag}=") for item in argv) > 1:
            raise JsonRpcError(INVALID_PARAMS, f"notesctl_run accepts {flag} at most once")
    for dest, flag in RUN_PATH_OPTIONS.get(command, {}).items():
        value = getattr(args, dest, None)
        if _is_set(value) and value != "-":
            check_run_path(str(value), f"{command} {flag}", folder=dest in _RUN_FOLDER_OPTIONS)
    if not run_writes:
        return args
    # mcp.run-writes is on: notes may change, but only through revision guards,
    # without reading local files, and without rich links unless mcp.rich-links is on.
    if getattr(args, "unguarded", False):
        raise JsonRpcError(INVALID_PARAMS, f"notesctl_run refuses {command} --unguarded; preview first and pass --if-revision")
    if command == "checklist" and args.replace:
        raise JsonRpcError(INVALID_PARAMS, "notesctl_run refuses checklist --replace")
    if command in {"compose", "import-markdown"} and args.file not in (None, "-"):
        raise JsonRpcError(
            INVALID_PARAMS, f"notesctl_run refuses {command} --file with a path; send the document as stdin with --file -"
        )
    if command == "compose":
        _check_run_content(args, stdin_text)
    if command == "link" and args.mode == "rich" and not preferences.get(preferences.MCP_RICH_LINKS):
        raise JsonRpcError(
            INVALID_PARAMS,
            "notesctl_run refuses link --mode rich, which makes this Mac download the page, unless the "
            "mcp.rich-links preference is on; use --mode hyperlink or raw",
        )
    return args


def _without_password_hints(rows: Any) -> Any:
    """Drop locked notes' password hints: a hint can give away the password, and AI apps never need it."""
    if isinstance(rows, list):
        return [{k: v for k, v in row.items() if k != "passwordHint"} if isinstance(row, dict) else row for row in rows]
    return rows


def _force_json(argv: list[str]) -> list[str]:
    """Return argv with any duplicate global output flags removed; _invoke prepends --json --no-color itself."""

    head = argv[: argv.index("--")] if "--" in argv else argv
    tail = argv[len(head):]
    return [item for item in head if item not in ("--json", "--no-color")] + tail


def _isolated_command(argv: list[str], *, long_read: bool = False) -> list[str]:
    """The command line that runs argv with this same NotesCTL package in a new process."""

    package_root = str(Path(__file__).resolve().parents[2])
    entry = [_LONG_READ_ENTRY, str(os.getpid())] if long_read else [_ISOLATED_ENTRY]
    return [sys.executable, "-I", "-S", "-c", *entry, package_root, "--json", "--no-color", *argv]


class RequestCancelled(Exception):
    """The client cancelled the request, and its command either never ran or only read and was stopped."""


class Executor:
    """Runs CLI invocations one at a time on a worker thread.

    The in-process CLI redirects the process-wide stdout and stdin, so calls
    cannot overlap; the transport still answers ping and listings concurrently.
    A long read such as transcription runs in its own process, so it can be
    stopped when it is cancelled. Other calls still wait for it here: waiting in
    the Capability Host instead, which also runs one command at a time, they
    could no longer be cancelled.
    """

    def __init__(self, *, isolate: bool = False):
        self.isolate = isolate
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notesctl-mcp")
        self._stop_long_reads = threading.Event()
        self._refused: tuple[float, tuple[int, str, str]] | None = None  # when the host last was busy, and its answer

    def close(self) -> None:
        self.stop_long_reads()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def stop_long_reads(self) -> None:
        """End the long read that is running and refuse new ones: the app they were for has gone."""

        self._stop_long_reads.set()

    def call_tool(
        self, spec: ToolSpec, arguments: dict[str, Any], *, cancelled: Callable[[], bool] | None = None
    ) -> dict[str, Any]:
        if spec.stages_file:
            # The private copy must outlive the command, which opens it before host dispatch.
            with staged_attachment(arguments) as staged:
                argv = spec.argv({**arguments, STAGED_FILE: staged})
                return self.run(argv, tool=spec.name, cancelled=cancelled, shape=spec.shape_result, limit=spec.result_limit)
        argv = spec.argv(arguments)
        if spec.long_read:
            def stopped() -> bool:
                return self._stop_long_reads.is_set() or (cancelled is not None and cancelled())

            return self.run(
                argv, tool=spec.name, cancelled=stopped, shape=spec.shape_result, limit=spec.result_limit, long_read=True
            )
        stdin_text = ""
        shape = spec.shape_result
        if spec.shape_for_call is not None:
            shape = partial(spec.shape_for_call, arguments)
        if spec.name == "notesctl_run":
            # Validate on the worker: argparse prints while it parses, and only that thread redirects stdout.
            stdin_text = str(arguments.get("stdin") or "")
            args = self._on_worker(cancelled, _validate_run_argv, argv, stdin_text)
            command = getattr(args, "command", None)
            if command == "show":
                shape = fit_run_note
            elif command == "export":
                shape = partial(fit_export, one_note=args.note_id is not None)
        return self.run(
            argv, stdin_text=stdin_text, tool=spec.name, cancelled=cancelled, shape=shape, limit=spec.result_limit
        )

    def run(
        self,
        argv: list[str],
        *,
        stdin_text: str = "",
        tool: str = "notesctl_run",
        cancelled: Callable[[], bool] | None = None,
        shape: Callable[[Any], Any] | None = None,
        limit: int = RESULT_BYTE_LIMIT,
        long_read: bool = False,
    ) -> dict[str, Any]:
        """Run one CLI invocation and wrap it in the result envelope; ``shape`` reshapes a successful result."""

        argv = _force_json(argv)
        if shape is None and _first_command(argv) == "locked":
            shape = _without_password_hints
        started = time.perf_counter()
        exit_code, stdout, stderr = self._command(argv, stdin_text, cancelled, long_read=long_read)
        return envelope(
            tool=tool,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_seconds=time.perf_counter() - started,
            shape=shape,
            limit=limit,
        )

    def run_raw(
        self, argv: list[str], *, stdin_text: str = "", cancelled: Callable[[], bool] | None = None
    ) -> tuple[int, str, str]:
        """Run one command on the worker and return (exit code, stdout, stderr) unclipped.

        For callers that parse large JSON themselves, such as the desktop
        plugin; tool results keep going through ``run`` and its size cap.
        """

        return self._command(_force_json(argv), stdin_text, cancelled)

    def _on_worker(self, cancelled: Callable[[], bool] | None, function: Callable[..., Any], *args: Any) -> Any:
        """Run ``function`` on the worker and return its result. A request cancelled while it waits never runs."""

        future = self._pool.submit(function, *args)
        while not future.done():
            wait([future], timeout=0.2)
            # cancel() works only while the command still waits, so one that may be saving a note finishes.
            if cancelled is not None and cancelled() and future.cancel():
                break
        if future.cancelled():  # here, or by close() when the app has gone
            raise RequestCancelled
        return future.result()

    def _command(
        self, argv: list[str], stdin_text: str, cancelled: Callable[[], bool] | None, *, long_read: bool = False
    ) -> tuple[int, str, str]:
        queued = time.monotonic()

        def start() -> tuple[int, str, str]:
            if cancelled is not None and cancelled():
                raise RequestCancelled
            # The host refuses a command after 45 seconds behind another app's transcription. Calls that
            # waited here meanwhile get the same answer: 45 seconds more and their app would retry them.
            if self._refused is not None and queued < self._refused[0]:
                return self._refused[1]
            result = self._run_long_read(argv, stdin_text, cancelled or (lambda: False)) if long_read else self._invoke(argv, stdin_text)
            if result[0] != 0 and '"code": "broker_busy"' in result[1]:
                self._refused = (time.monotonic(), result)
            return result

        return self._on_worker(cancelled, start)

    def _run_long_read(self, argv: list[str], stdin_text: str, cancelled: Callable[[], bool]) -> tuple[int, str, str]:
        # Its own process group, so stopping it also stops a helper it started. With the
        # Capability Host, the closed connection tells the host to stop its side.
        process = subprocess.Popen(
            _isolated_command(argv, long_read=True),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        )
        deadline = time.monotonic() + LONG_READ_TIMEOUT
        stdin: str | None = stdin_text
        try:
            while True:
                try:
                    stdout, stderr = process.communicate(stdin, timeout=0.2)
                    return process.returncode, stdout, stderr
                except subprocess.TimeoutExpired:
                    stdin = None  # communicate sends it once
                if cancelled():
                    raise RequestCancelled
                if time.monotonic() > deadline:
                    return 124, "", f"notesctl did not finish within {LONG_READ_TIMEOUT:.0f} seconds"
        finally:
            if process.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.communicate()

    def _invoke(self, argv: list[str], stdin_text: str) -> tuple[int, str, str]:
        if self.isolate:
            try:
                completed = subprocess.run(
                    _isolated_command(argv),
                    input=stdin_text,
                    capture_output=True,
                    text=True,
                    env=os.environ.copy(),
                    check=False,
                    timeout=ISOLATED_CALL_TIMEOUT,
                )
            except subprocess.TimeoutExpired as exc:
                stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                return 124, stdout, f"notesctl did not finish within {ISOLATED_CALL_TIMEOUT:.0f} seconds"
            return completed.returncode, completed.stdout, completed.stderr

        from notesctl.cli import main as cli_main

        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = 0
        old_stdin = sys.stdin
        sys.stdin = io.StringIO(stdin_text)
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    exit_code = int(cli_main(["--json", "--no-color", *argv]) or 0)
                except SystemExit as exc:
                    if isinstance(exc.code, int):
                        exit_code = exc.code
                    elif exc.code is not None:
                        exit_code = 1
                        stderr.write(str(exc.code))
                except Exception:  # noqa: BLE001 — a CLI crash becomes a tool error, not a dead server
                    exit_code = 1
                    stderr.write(traceback.format_exc())
        finally:
            sys.stdin = old_stdin
        return exit_code, stdout.getvalue(), stderr.getvalue()
