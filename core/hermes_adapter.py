"""Minimal Sahayak -> Hermes agent adapter (synthetic/demo scope only).

This is the smallest working bridge to a pinned local Hermes install. It is
deliberately boring: one bounded subprocess call, ``--format stream-json``
parsed into a typed result. No production database, no production memory, no
Telegram, no cloud provider, no retries.

Safety properties are structural, not advisory:

* every launch passes ``--safe-mode --ignore-user-config --ignore-rules``;
* the toolset is an explicit allow-list, default ``("todo",)`` — no filesystem,
  no terminal, no browser, no memory writes;
* turns and wall-clock are bounded;
* a prompt carrying a credential-shaped value is refused locally, before it
  can reach the agent (reuses :func:`core.memory.facts.contains_secret`);
* "memory" here is a read-only module-level fixture, never the real store.

Wire format note (Hermes ``stream-json``): one JSON object per line, interleaved
with plain-text status lines (``Session: …``) that are skipped. The final answer
arrives in a ``result`` frame; ``text`` frames are deltas and are only used as a
fallback when no ``result`` frame is present.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from core.memory.facts import contains_secret

DEFAULT_MODEL: Final = "qwen3:4b"  # the only installed Ollama model that supports tools
DEFAULT_PROVIDER: Final = "ollama"
DEFAULT_BASE_URL: Final = "http://localhost:11434/v1"


@dataclass(frozen=True, slots=True)
class ProviderPreset:
    """How one Hermes-native provider is addressed.

    ``api_key_env`` names the environment variable Hermes itself reads for that
    provider. The key is handed over in the CHILD'S ENVIRONMENT only — never in
    argv, never in a ``--api-key`` flag, so it cannot surface in a process
    listing or in an exception message quoting the command.
    """

    provider: str
    model: str
    base_url: str | None
    api_key_env: str | None
    # When the transport reads a different variable than the one the key is
    # stored under (Gemini key over the OpenAI-compatible transport), the value
    # is written here. Only ever this provider's own key is written.
    key_target_env: str | None = None


#: Hermes' own provider ids. Cloud entries deliberately carry ``base_url=None``
#: so Hermes uses its native default endpoint for that provider.
PROVIDERS: Final[dict[str, ProviderPreset]] = {
    "ollama": ProviderPreset("ollama", "qwen3:4b", DEFAULT_BASE_URL, None),
    "openai": ProviderPreset("openai", "gpt-4o-mini", None, "OPENAI_API_KEY"),
    "gemini": ProviderPreset("gemini", "gemini-3.5-flash-lite", None, "GEMINI_API_KEY"),
    # Gemini over Google's OpenAI-compatible surface. Hermes' native ``gemini``
    # provider crashed its managed worker before any request on 2026-12-14
    # (managed_worker_failed, 0 tokens, no logged exception), while the OpenAI
    # transport is proven. Same provider model, same key variable, explicit
    # endpoint — no custom integration code.
    # Sahayak Model Bridge: Hermes -> loopback bridge -> Sahayak LiteLLM adapter.
    # The single Hermes-visible model id maps to Token Harbor qwen3.7-flash.
    "sahayak": ProviderPreset(
        "sahayak-bridge", "sahayak-qwen37-flash", None, "SAHAYAK_BRIDGE_TOKEN"
    ),
    "gemini_compat": ProviderPreset(
        "openai",
        "gemini-3.5-flash-lite",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",  # the OpenAI-compatible transport reads this name
    ),
}


class HermesUnavailable(RuntimeError):
    """Hermes could not be located, launched, or finished in time."""


class HermesRefused(RuntimeError):
    """The request was refused locally and never reached Hermes."""


@dataclass(frozen=True, slots=True)
class SyntheticFact:
    """One read-only synthetic memory entry (never production data)."""

    key: str
    value: str


SYNTHETIC_FACTS: Final[tuple[SyntheticFact, ...]] = (
    SyntheticFact("observatory", "Vela-101"),
    SyntheticFact("workshop", "Anvil-303"),
    SyntheticFact("vineyard", "Solace-404"),
    SyntheticFact("lighthouse", "Beacon-707"),
)


@dataclass(frozen=True, slots=True)
class HermesReply:
    """A parsed Hermes turn."""

    text: str
    session_id: str | None
    tools_used: tuple[str, ...]
    exit_code: int
    tokens: dict[str, int]


def default_hermes_exe() -> Path | None:
    """Resolve the Hermes entry point from ``HERMES_EXE`` or ``PATH``."""
    from_env = os.environ.get("HERMES_EXE")
    if from_env:
        return Path(from_env)
    found = shutil.which("hermes")
    return Path(found) if found else None


def _tokens(text: str) -> tuple[str, ...]:
    cleaned = "".join(char.lower() if char.isalnum() else " " for char in text)
    return tuple(cleaned.split())


def search_synthetic_memory(query: str, *, limit: int = 3) -> tuple[SyntheticFact, ...]:
    """Read-only keyword search over :data:`SYNTHETIC_FACTS`.

    Reads a module-level tuple and nothing else: no session, no transaction, no
    embedding call, no write path exists here at all.
    """
    wanted = set(_tokens(query))
    if not wanted:
        return ()
    scored: list[tuple[int, SyntheticFact]] = []
    for fact in SYNTHETIC_FACTS:
        overlap = len(wanted & set(_tokens(f"{fact.key} {fact.value}")))
        if overlap:
            scored.append((overlap, fact))
    scored.sort(key=lambda item: (-item[0], item[1].key))
    return tuple(fact for _, fact in scored[: max(0, limit)])


def synthetic_memory_context(query: str, *, limit: int = 3) -> str:
    """Render the read-only synthetic hits as prompt-ready ``- key = value`` lines."""
    return "\n".join(
        f"- {hit.key} = {hit.value}" for hit in search_synthetic_memory(query, limit=limit)
    )


def _parse_stream(stdout: str, *, exit_code: int) -> HermesReply:
    text = ""
    session_id: str | None = None
    tools: list[str] = []
    tokens: dict[str, int] = {}
    streamed: list[str] = []

    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type") or "")
        if kind == "tool_use":
            name = str(event.get("name") or "")
            if name and name not in tools:
                tools.append(name)
        elif kind == "text":
            delta = event.get("text")
            if isinstance(delta, str):
                streamed.append(delta)
        elif kind == "result":
            final = event.get("text")
            if isinstance(final, str) and final.strip():
                text = final.strip()
            sid = event.get("session_id")
            if isinstance(sid, str) and sid:
                session_id = sid
            raw_tokens = event.get("tokens")
            if isinstance(raw_tokens, dict):
                tokens = {str(k): v for k, v in raw_tokens.items() if isinstance(v, int)}

    if not text:
        text = "".join(streamed).strip()
    return HermesReply(
        text=text,
        session_id=session_id,
        tools_used=tuple(tools),
        exit_code=exit_code,
        tokens=tokens,
    )


def _kill_tree(process: subprocess.Popen[str]) -> None:
    """Kill a Hermes process AND its descendants.

    ``subprocess.run(timeout=...)`` kills only the direct child. Hermes re-execs
    itself in a python grandchild, which would survive as an orphan and keep its
    handle on the model. Windows uses ``taskkill /T``; POSIX kills the group.
    """
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    else:
        import signal

        # Capability probe, not attribute access: Windows stubs lack these.
        getpgid = getattr(os, "getpgid", None)
        killpg = getattr(os, "killpg", None)
        sigkill = getattr(signal, "SIGKILL", None)
        try:
            if getpgid is not None and killpg is not None and sigkill is not None:
                killpg(getpgid(process.pid), sigkill)
            else:
                process.kill()
        except OSError:
            process.kill()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


class HermesAdapter:
    """One bounded, safe-mode Hermes call per :meth:`ask`."""

    def __init__(
        self,
        hermes_exe: Path | None = None,
        *,
        provider: str = DEFAULT_PROVIDER,
        model: str | None = None,
        base_url: str | None = None,
        toolsets: tuple[str, ...] = ("todo",),
        max_turns: int = 3,
        timeout_seconds: float = 600.0,
        ignore_user_config: bool = True,
        profile: str | None = None,
        native: bool = False,
        safe_mode: bool = True,
    ) -> None:
        resolved = hermes_exe or default_hermes_exe()
        if resolved is None:
            raise HermesUnavailable(
                "Hermes entry point not found: set HERMES_EXE or put `hermes` on PATH"
            )
        if not resolved.is_file():
            raise HermesUnavailable(f"Hermes entry point is not a file: {resolved}")
        preset = PROVIDERS.get(provider)
        if preset is None:
            raise HermesUnavailable(
                f"unsupported provider {provider!r}; known providers: {sorted(PROVIDERS)}"
            )
        self._exe = resolved
        self._provider = preset.provider
        self._model = model or preset.model
        self._base_url = preset.base_url if base_url is None else base_url
        self._api_key_env = preset.api_key_env
        self._key_target_env = preset.key_target_env or preset.api_key_env
        self._toolsets = toolsets
        self._max_turns = max(1, max_turns)
        self._timeout = timeout_seconds
        # When False, Hermes reads the dedicated dev profile config (which turns
        # the tool_search bridge off); True keeps every run independent of it.
        self._ignore_user_config = ignore_user_config
        # Dedicated Hermes profile = its own state.db, session history and
        # gateway. Keeps this integration out of the owner's default profile,
        # which accumulates unknown_execution sessions that block new turns.
        self._profile = profile
        # --native runs the turn in-process instead of via the shared gateway.
        # The gateway keeps ITS OWN environment, so a key handed to the CLI is
        # invisible to a gateway-spawned worker (observed: HTTP 400 "Please pass
        # a valid API key" while the same key worked via LiteLLM).
        self._native = native
        self._safe_mode = safe_mode

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    def ask(
        self, prompt: str, *, cwd: Path | None = None, api_key: str | None = None
    ) -> HermesReply:
        """Send one prompt and parse the structured answer.

        ``api_key`` is forwarded to the child process ENVIRONMENT only (Hermes
        reads the provider's own variable). It is never placed in argv, so it
        cannot leak through a process listing, a logged command, or an error
        message. Raises :class:`HermesRefused` for a credential-shaped prompt
        and :class:`HermesUnavailable` when the process cannot run or times out.
        """
        if contains_secret(prompt):
            raise HermesRefused("prompt looks like it carries a credential; refusing to forward it")

        child_env: dict[str, str] | None = None
        overrides: dict[str, str] = {}
        if self._profile:
            overrides["HERMES_PROFILE"] = self._profile
        if self._api_key_env is not None:
            key = (api_key or os.environ.get(self._api_key_env, "")).strip()
            if not key:
                raise HermesUnavailable(
                    f"{self._api_key_env} is not set; refusing an unauthenticated {self._provider} run"
                )
            overrides[self._key_target_env or self._api_key_env] = key
        if overrides:
            child_env = {**os.environ, **overrides}

        command = [
            str(self._exe),
            "chat",
            "-q",
            prompt,
            "--oneshot",
            "-m",
            self._model,
            "--provider",
            self._provider,
        ]
        if self._base_url is not None:
            # Cloud providers keep Hermes' native default endpoint.
            command += ["--base-url", self._base_url]
        if self._safe_mode:
            command.append("--safe-mode")
        if self._ignore_user_config:
            command.append("--ignore-user-config")
        command += [
            "--ignore-rules",
            "-t",
            ",".join(self._toolsets),
            "--max-turns",
            str(self._max_turns),
            "--format",
            "stream-json",
        ]
        if self._native:
            command.append("--native")
        try:
            process = subprocess.Popen(
                command,
                cwd=str(cwd) if cwd is not None else None,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                # Key travels here, never in argv.
                env=child_env,
                # New process group so a timeout can kill the WHOLE tree below.
                creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0),
            )
        except OSError as exc:
            raise HermesUnavailable(f"Hermes could not be launched: {exc}") from exc

        try:
            stdout, _stderr = process.communicate(timeout=self._timeout)
        except subprocess.TimeoutExpired as exc:
            # subprocess.run would kill only the direct child; Hermes re-execs a
            # python grandchild, which would survive as an orphan. Kill the tree.
            _kill_tree(process)
            raise HermesUnavailable(f"Hermes did not finish within {self._timeout:.0f}s") from exc

        return _parse_stream(stdout or "", exit_code=process.returncode)
