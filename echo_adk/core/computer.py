"""A computer of its own for every bot: the ``echo.adk.computer.*`` capability family.

Four capabilities, handled inside the ADK (they are never sent to the Echo gate):

==================================  ====  ===========================================================
``echo.adk.computer.exec``          t1    run one argv (no shell) in the bot's computer
``echo.adk.computer.fs.read``       t0    read a text file of the bot's workspace, in pages
``echo.adk.computer.fs.write``      t1    write or append a text file in the bot's workspace
``echo.adk.computer.browser.fetch`` t1    fetch one public http(s) URL from the bot's computer
==================================  ====  ===========================================================

The binding is the point. :class:`ComputerBroker` takes the bot from the **run's** ``bot_id`` (the
``context`` the service passes for a bot turn), never from the model's params, so a bot can only ever
reach its own computer; a run that is not a bot turn is refused. Everything else is the ordinary
governance: the capability must be in the registry (it is only when a backend is configured), in the
agent's allowlist and in the Lease; every call is an Envelope, has a receipt, and is journalled as
in flight before it starts, so a restart never runs a command twice.

What a computer *is* stays outside this package: the broker delegates to an injected
:class:`ComputerBackend`. This repository ships the interface and the governance, not a container
runtime.

Nothing is cut silently: output larger than the inline budget is stored in full in the bot's own
workspace under ``.echo/`` and the Envelope says where and how large it is; ``fs.read`` pages through
any file with ``offset``.
"""

from __future__ import annotations

import importlib
import ipaddress
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional, Protocol, runtime_checkable

from .broker import Broker, BrokerError
from .log import get_logger
from .policy import CapabilityRegistry
from .redact import redact_value
from .types import Capability, Envelope, Lease, ValidationError, is_id

log = get_logger("computer")

COMPUTER_PROVIDER = "echo-computer"
EXEC = "echo.adk.computer.exec"
FS_READ = "echo.adk.computer.fs.read"
FS_WRITE = "echo.adk.computer.fs.write"
BROWSER_FETCH = "echo.adk.computer.browser.fetch"

MAX_ARGV = 64
MAX_ARG_CHARS = 4096
MAX_PATH_CHARS = 512
MAX_URL_CHARS = 2000
MAX_WRITE_CHARS = 60_000  # params as a whole are capped at 64 KiB by the policy
DEFAULT_TIMEOUT_S = 60
MAX_TIMEOUT_S = 600
DEFAULT_READ_BYTES = 16_000
MAX_READ_BYTES = 64_000
INLINE_OUTPUT_CHARS = 8_000
RESERVED_DIR = ".echo"  # the broker's own spill area inside a workspace; bots read it, never write it

COMPUTER_CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        EXEC,
        1,
        "computer.exec",
        {
            "type": "object",
            "properties": {
                "argv": {"type": "array"},
                "cwd": {"type": "string"},
                "timeout_s": {"type": "integer"},
            },
            "required": ["argv"],
        },
        "unknown",
        "exec",
        "Run one command (argv list, no shell) in this bot's own computer; cwd is relative to its workspace",
    ),
    Capability(
        FS_READ,
        0,
        "computer.fs.read",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer"},
                "max_bytes": {"type": "integer"},
            },
            "required": ["path"],
        },
        "unknown",
        "read",
        "Read a text file of this bot's workspace (relative path); page with offset = the previous next_offset",
    ),
    Capability(
        FS_WRITE,
        1,
        "computer.fs.write",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "append": {"type": "boolean"},
            },
            "required": ["path", "content"],
        },
        "unknown",
        "write",
        "Write (or append to) a text file in this bot's workspace (relative path)",
    ),
    Capability(
        BROWSER_FETCH,
        1,
        "computer.net.fetch",
        {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "timeout_s": {"type": "integer"},
            },
            "required": ["url"],
        },
        "unknown",
        "fetch",
        "Fetch one public http(s) URL from this bot's computer and return the page text",
    ),
)
COMPUTER_CAPABILITY_IDS: frozenset[str] = frozenset(cap.id for cap in COMPUTER_CAPABILITIES)
_ALLOWED_PARAMS: dict[str, frozenset[str]] = {cap.id: frozenset(cap.input_schema["properties"]) for cap in COMPUTER_CAPABILITIES}


class ComputerError(Exception):
    """A backend could not do what was asked. ``code`` is ``invalid`` (the request) or ``unavailable`` (the computer)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code if code in ("invalid", "unavailable") else "unavailable"
        super().__init__(message)


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass(frozen=True)
class FileChunk:
    """One page of a file. ``next_offset`` is where the next page starts; ``size`` is the whole file in bytes."""

    content: str
    next_offset: int
    size: int


@dataclass(frozen=True)
class FetchResult:
    status: int
    content_type: str
    body: str
    final_url: str


@runtime_checkable
class ComputerBackend(Protocol):
    """What a per-bot computer must be able to do. One computer per ``bot_id``; nothing shared between bots.

    An implementation MUST, for every method:

    * key everything on ``bot_id`` (32 lowercase hex) and never let one bot's call reach another bot's
      computer, files or network identity;
    * confine ``path`` and ``cwd`` to that bot's workspace even against symlinks (the broker has already
      refused absolute paths and ``..``, but only the backend can see the real filesystem);
    * run ``argv`` without a shell, without the host's environment and without any credential;
    * give the computer no network unless it was provisioned with one, and for ``fetch`` refuse loopback,
      link-local and private destinations after DNS resolution (the broker checks only literal hosts);
    * return complete output (the broker stores what does not fit inline; it never cuts it);
    * raise :class:`ComputerError` for an expected failure; anything else is reported as ``unavailable``.
    """

    def exec(self, bot_id: str, argv: Sequence[str], *, cwd: Optional[str], timeout_s: int) -> ExecResult: ...

    def read_file(self, bot_id: str, path: str, *, offset: int, max_bytes: int) -> FileChunk: ...

    def write_file(self, bot_id: str, path: str, content: str, *, append: bool) -> int: ...

    def fetch(self, bot_id: str, url: str, *, timeout_s: int) -> FetchResult: ...

    def destroy(self, bot_id: str) -> None: ...


def utf8_page(data: bytes, offset: int, max_bytes: int) -> FileChunk:
    """Cut one page out of a file's bytes without splitting a UTF-8 character (a helper for backends)."""
    size = len(data)
    start = max(0, min(offset, size))
    end = min(size, start + max(1, max_bytes))
    while end < size and end > start and (data[end] & 0xC0) == 0x80:
        end -= 1  # do not end inside a multi-byte character
    return FileChunk(data[start:end].decode("utf-8", "replace"), end, size)


def register_computer_capabilities(registry: CapabilityRegistry) -> None:
    """Add the family to a default-deny registry. Call this only when a backend is configured."""
    for cap in COMPUTER_CAPABILITIES:
        registry.register(cap)


def load_backend(spec: str) -> ComputerBackend:
    """Build a backend from ``package.module:factory`` (operator configuration, e.g. the service's environment).

    The factory is called with no arguments and must return an object with the five backend methods."""
    module_name, _, attribute = (spec or "").partition(":")
    if not module_name or not attribute or not all(part.isidentifier() for part in module_name.split(".")) or not attribute.isidentifier():
        raise ValidationError("computer backend must be given as package.module:factory")
    try:
        factory = getattr(importlib.import_module(module_name), attribute)
    except (ImportError, AttributeError) as exc:
        raise ValidationError(f"computer backend {spec!r} cannot be loaded: {type(exc).__name__}: {exc}")
    backend = factory()
    if not isinstance(backend, ComputerBackend):
        raise ValidationError(f"computer backend {spec!r} does not implement exec, read_file, write_file, fetch and destroy")
    return backend


# --------------------------------------------------------------------------- request validation


def check_path(value: Any, what: str = "path") -> str:
    """A path inside the bot's workspace: relative, POSIX, no ``..``, no control characters."""
    if not isinstance(value, str) or not value or len(value) > MAX_PATH_CHARS:
        raise ComputerError("invalid", f"{what} must be a relative path of at most {MAX_PATH_CHARS} characters")
    if value.startswith(("/", "~")) or "\\" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ComputerError("invalid", f"{what} must be relative to the bot's workspace, with forward slashes and no control characters")
    parts = value.rstrip("/").split("/")
    if any(part in ("", "..") for part in parts):
        raise ComputerError("invalid", f"{what} must not contain empty or '..' segments")
    cleaned = "/".join(part for part in parts if part != ".")
    if not cleaned:
        raise ComputerError("invalid", f"{what} must name a file or directory inside the workspace")
    return cleaned


def check_argv(value: Any) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ARGV:
        raise ComputerError("invalid", f"argv must be a list of 1 to {MAX_ARGV} strings (the program and its arguments; no shell)")
    for item in value:
        if not isinstance(item, str) or len(item) > MAX_ARG_CHARS or "\x00" in item:
            raise ComputerError("invalid", f"every argv entry must be a string of at most {MAX_ARG_CHARS} characters")
    if not value[0].strip():
        raise ComputerError("invalid", "argv[0] must name the program to run")
    return list(value)


def check_url(value: Any) -> str:
    """A public http(s) URL without credentials. Literal loopback, private and link-local hosts are refused here;
    names that resolve to such addresses are the backend's to refuse."""
    if not isinstance(value, str) or not value or len(value) > MAX_URL_CHARS:
        raise ComputerError("invalid", f"url must be an http(s) URL of at most {MAX_URL_CHARS} characters")
    parts = urllib.parse.urlsplit(value)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or parts.username or parts.password:
        raise ComputerError("invalid", "url must be http(s), name a host and carry no credentials")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ComputerError("invalid", "url must be a public address; local names are refused")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return value
    if not address.is_global:
        raise ComputerError("invalid", "url must be a public address; loopback, private and link-local addresses are refused")
    return value


def _integer(params: Mapping[str, Any], name: str, default: int, low: int, high: int) -> int:
    value = params.get(name, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ComputerError("invalid", f"{name} must be an integer between {low} and {high}")
    return value


# --------------------------------------------------------------------------- the broker


class ComputerBroker:
    """A :class:`~echo_adk.core.broker.Broker` that serves the computer family itself and passes every other
    capability to ``inner`` unchanged."""

    def __init__(self, inner: Broker, backend: ComputerBackend, *, inline_chars: int = INLINE_OUTPUT_CHARS) -> None:
        if not isinstance(backend, ComputerBackend):
            raise ValidationError("backend does not implement the ComputerBackend protocol")
        self.inner = inner
        self.backend = backend
        self.inline_chars = int(inline_chars)

    def __getattr__(self, name: str) -> Any:  # key_present, provider, ... of the wrapped broker
        return getattr(self.inner, name)

    def invoke(
        self,
        capability: str,
        params: Mapping[str, Any],
        lease: Optional[Lease],
        *,
        run_id: str,
        step: int,
        tier: Optional[int],
        context: Optional[Mapping[str, Any]] = None,
    ) -> Envelope:
        if capability not in COMPUTER_CAPABILITY_IDS:
            return self.inner.invoke(capability, params, lease, run_id=run_id, step=step, tier=tier, context=context)

        def refuse(verdict: str, error: str, *, needs: Optional[str] = None, how: Optional[str] = None, code: str = "") -> Envelope:
            return Envelope(
                run_id=run_id,
                step=step,
                kind="cap",
                verdict=verdict,
                ok=False,
                capability=capability,
                tier=tier,
                needs=needs,
                how=how,
                data={"error": error, "code": code or verdict},
            )

        # R3: the lease is checked before anything is done.
        if lease is None or not lease.permits(capability):
            return refuse(
                "gated",
                "lease does not permit this capability",
                needs=f"lease scope {capability}",
                how=f"re-mint the Lease with {capability} listed in scopes",
            )
        if lease.expired() or lease.exhausted():
            return refuse("gated", "lease expired or exhausted", needs="lease renewal", how="mint a fresh Lease")
        bot_id = (context or {}).get("bot_id")
        if not is_id(bot_id):
            return refuse(
                "denied",
                "computer capabilities are bound to a bot: this run is not a bot turn, so it has no computer",
                how="message a bot whose agent and lease list this capability",
            )
        given = dict(params or {})
        unknown = sorted(set(given) - _ALLOWED_PARAMS[capability])
        if unknown:
            # also what stops a model from naming another bot: the computer comes from the run, not from params
            return refuse("denied", f"unknown param(s) {unknown}; the computer is chosen by the run, not by params", code="invalid")
        try:
            request = self._prepare(capability, given)
        except ComputerError as exc:
            return refuse("denied", str(exc), code="invalid")  # a malformed request: nothing ran, the lease is untouched
        started = time.monotonic()
        lease.consume()
        try:
            data = self._perform(capability, str(bot_id), request, run_id, step)
        except ComputerError as exc:
            # the computer answered "no" (missing file, no network, ...): an ordinary result the bot can act on
            data = {"ok": False, "error": str(exc), "code": exc.code, "provider": COMPUTER_PROVIDER}
        except Exception as exc:  # a backend bug must not take the run down with a traceback
            log.error("computer_backend_failed", capability=capability, bot_id=bot_id, exc_info=True)
            raise BrokerError("unavailable", f"the bot computer backend failed: {type(exc).__name__}", provider=COMPUTER_PROVIDER) from None
        cleaned, redacted = redact_value(data)
        return Envelope(
            run_id=run_id,
            step=step,
            kind="cap",
            verdict="allowed",
            ok=cleaned.get("ok", True) is not False,
            capability=capability,
            tier=tier,
            redacted=redacted,
            duration_ms=int((time.monotonic() - started) * 1000),
            data=cleaned,
        )

    @staticmethod
    def _prepare(capability: str, params: Mapping[str, Any]) -> dict[str, Any]:
        """Validate one request completely before the lease is consumed or the backend is touched."""
        if capability == EXEC:
            cwd = params.get("cwd")
            return {
                "argv": check_argv(params.get("argv")),
                "cwd": check_path(cwd, "cwd") if cwd is not None else None,
                "timeout_s": _integer(params, "timeout_s", DEFAULT_TIMEOUT_S, 1, MAX_TIMEOUT_S),
            }
        if capability == FS_READ:
            return {
                "path": check_path(params.get("path")),
                "offset": _integer(params, "offset", 0, 0, 2**53),
                "max_bytes": _integer(params, "max_bytes", DEFAULT_READ_BYTES, 1, MAX_READ_BYTES),
            }
        if capability == FS_WRITE:
            path = check_path(params.get("path"))
            if path == RESERVED_DIR or path.startswith(RESERVED_DIR + "/"):
                raise ComputerError("invalid", f"{RESERVED_DIR}/ is kept for stored command and page output; write somewhere else")
            content = params.get("content")
            if not isinstance(content, str) or len(content) > MAX_WRITE_CHARS:
                raise ComputerError("invalid", f"content must be text of at most {MAX_WRITE_CHARS} characters; append in parts for more")
            append = params.get("append", False)
            if not isinstance(append, bool):
                raise ComputerError("invalid", "append must be true or false")
            return {"path": path, "content": content, "append": append}
        return {
            "url": check_url(params.get("url")),
            "timeout_s": _integer(params, "timeout_s", 30, 1, 120),
        }

    def _perform(self, capability: str, bot_id: str, request: dict[str, Any], run_id: str, step: int) -> dict[str, Any]:
        backend = self.backend
        if capability == EXEC:
            result = backend.exec(bot_id, request["argv"], cwd=request["cwd"], timeout_s=request["timeout_s"])
            data: dict[str, Any] = {"ok": result.exit_code == 0 and not result.timed_out, "exit_code": result.exit_code}
            if result.timed_out:
                data["timed_out"] = True
                data["error"] = f"the command did not finish within {request['timeout_s']} s and was stopped"
            data.update(self._whole_or_stored(bot_id, "stdout", result.stdout, f"{RESERVED_DIR}/outputs/{run_id}-{step}.stdout"))
            data.update(self._whole_or_stored(bot_id, "stderr", result.stderr, f"{RESERVED_DIR}/outputs/{run_id}-{step}.stderr"))
            return data
        if capability == FS_READ:
            chunk = backend.read_file(bot_id, request["path"], offset=request["offset"], max_bytes=request["max_bytes"])
            eof = chunk.next_offset >= chunk.size
            data = {
                "ok": True,
                "path": request["path"],
                "content": chunk.content,
                "offset": request["offset"],
                "next_offset": chunk.next_offset,
                "size": chunk.size,
                "eof": eof,
            }
            if not eof:
                data["how"] = f"{chunk.size - chunk.next_offset} more byte(s): call {FS_READ} again with offset={chunk.next_offset}"
            return data
        if capability == FS_WRITE:
            written = backend.write_file(bot_id, request["path"], request["content"], append=request["append"])
            return {"ok": True, "path": request["path"], "bytes_written": written, "append": request["append"]}
        page = backend.fetch(bot_id, request["url"], timeout_s=request["timeout_s"])
        data = {"ok": 200 <= page.status < 400, "status": page.status, "content_type": page.content_type, "final_url": page.final_url}
        data.update(self._whole_or_stored(bot_id, "body", page.body, f"{RESERVED_DIR}/fetch/{run_id}-{step}.body"))
        return data

    def _whole_or_stored(self, bot_id: str, name: str, text: str, path: str) -> dict[str, Any]:
        """Return ``text`` inline when it fits. Otherwise store all of it in the bot's workspace and return the
        beginning plus where the rest is. If it cannot be stored it is returned whole: it is never cut."""
        if len(text) <= self.inline_chars:
            return {name: text}
        size = len(text.encode("utf-8"))
        try:
            self.backend.write_file(bot_id, path, text, append=False)
        except Exception as exc:
            log.error("computer_output_not_stored", bot_id=bot_id, path=path, error=type(exc).__name__)
            return {name: text, f"{name}_note": "too large for the inline budget and could not be stored; returned in full"}
        return {
            name: text[: self.inline_chars],
            f"{name}_complete": False,
            f"{name}_bytes": size,
            f"{name}_path": path,
            f"{name}_how": f"the first {self.inline_chars} characters are shown; all {size} bytes are in {path}: page with {FS_READ}",
        }
