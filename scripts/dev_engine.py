"""Start the local real-engine preview server bound to 127.0.0.1 only.

Starts ``uvicorn chapterverse.app:app`` with one worker (matching ``deploy/entrypoint.sh``),
removes ``DATABASE_URL`` and all Modal settings from the environment, disables Cloudflare
Access header enforcement for local Vite proxy requests, validates required corpus and
store paths before starting, and optionally launches the Vite frontend proxy.

Usage (from repo root):
    uv run python scripts/dev_engine.py [--port 8000] [--env-file PATH] [--check] [--with-web]
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from chapterverse.config import DEFAULT_STORE_DIR, ConfigError, Settings

LOCAL_HOST: Final = "127.0.0.1"
DEFAULT_PORT: Final = 8000
MIN_CAP_SALT_LEN: Final = 32
PROVIDERS: Final = ("groq", "cloudflare")
GEN_ALLOWED_PROVIDERS: Final = ("groq", "cloudflare", "vercel", "gemini", "nvidia")
DEFAULT_WEB_DIR: Final = Path(__file__).resolve().parents[1] / "web"
_MAX_PORT: Final = 65535
_ENV_KEY_RE: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_STOP_WAIT_S: Final = 5.0
_POLL_INTERVAL_S: Final = 0.2


def _strip_modal_providers(raw: str | None, *, allowed: tuple[str, ...] = PROVIDERS) -> str:
    if not raw:
        return ",".join(allowed)
    kept = [p.strip().lower() for p in raw.split(",") if p.strip() and p.strip().lower() in allowed]
    return ",".join(kept) if kept else ",".join(allowed)


def load_env_file(path: Path) -> dict[str, str]:
    """Parse an external ``KEY=VALUE`` env file without executing it or leaking values.

    Raises:
        ConfigError: the file does not exist or contains a malformed line.
    """
    expanded = path.expanduser()
    if not expanded.is_file():
        raise ConfigError(f"env file not found: {expanded}")

    parsed: dict[str, str] = {}
    for lineno, raw_line in enumerate(expanded.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            raise ConfigError(f"invalid line {lineno} in env file {expanded} (expected KEY=VALUE)")
        key_raw, val_raw = line.split("=", 1)
        key = key_raw.strip()
        if not _ENV_KEY_RE.match(key):
            raise ConfigError(f"invalid variable name on line {lineno} in env file {expanded}")
        val = val_raw.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):  # noqa: PLR2004
            val = val[1:-1]
        parsed[key] = val
    return parsed


def _autowire_local_artefacts(env: dict[str, str]) -> None:
    store_dir = Path(env.get("STORE_DIR") or str(DEFAULT_STORE_DIR)).expanduser()
    artefact_root = store_dir.parent

    if not env.get("SYMSPELL_DICT", "").strip():
        dict_path = artefact_root / "symspell" / "dictionary.txt"
        if dict_path.is_file():
            env["SYMSPELL_DICT"] = str(dict_path)

    if not env.get("DENSE_DIR", "").strip() and not env.get("DENSE_MODEL_DIR", "").strip():
        models_dir = artefact_root / "models"
        dense_index = artefact_root / "dense" / "index"
        dense_dir = (
            dense_index
            if (dense_index / "dense-manifest.json").is_file()
            else artefact_root / "dense"
        )
        if (dense_dir / "dense-manifest.json").is_file() and (
            models_dir / "models-manifest.json"
        ).is_file():
            env["DENSE_DIR"] = str(dense_dir)
            env["DENSE_MODEL_DIR"] = str(models_dir)

    if not env.get("CLARIFY_PRIOR_PATH", "").strip():
        clarify_path = artefact_root / "clarify" / "clarify_prior.json"
        if clarify_path.is_file():
            env["CLARIFY_PRIOR_PATH"] = str(clarify_path)

    if not env.get("PIT_LIMITS_PATH", "").strip():
        pit_path = artefact_root / "pit" / "limits.json"
        if pit_path.is_file():
            env["PIT_LIMITS_PATH"] = str(pit_path)


def build_preview_env(
    environ: Mapping[str, str] | None = None,
    *,
    env_file: Path | None = None,
) -> dict[str, str]:
    """Build local preview env with ``DATABASE_URL`` and Modal settings removed.

    When ``env_file`` is given, explicit values in ``environ`` take precedence over it.
    """
    source = os.environ if environ is None else environ
    merged: dict[str, str] = {}
    if env_file is not None:
        merged.update(load_env_file(env_file))
    merged.update(source)

    env = {
        k: v
        for k, v in merged.items()
        if k != "DATABASE_URL" and not k.startswith("MODAL_") and k != "HOST"
    }
    env["GEN_PROVIDERS"] = _strip_modal_providers(
        env.get("GEN_PROVIDERS"), allowed=GEN_ALLOWED_PROVIDERS
    )
    env["JUDGE_PROVIDERS"] = _strip_modal_providers(env.get("JUDGE_PROVIDERS"), allowed=PROVIDERS)
    # Local Vite preview does not pass Cloudflare Access headers.
    env["REQUIRE_ACCESS_HEADERS"] = "0"
    if env.get("DAILY_ASK_CAP") != "0" and len(env.get("CAP_SALT", "").strip()) < MIN_CAP_SALT_LEN:
        env["DAILY_ASK_CAP"] = "0"
    _autowire_local_artefacts(env)
    return env


def validate_preview_env(env: Mapping[str, str]) -> Settings:
    """Validate required index and text store paths before starting uvicorn.

    Raises:
        ConfigError: a required env var is missing/invalid or its target path does not exist.
    """
    settings = Settings.from_env(env)
    if not settings.router_index.is_dir():
        raise ConfigError(
            f"ROUTER_INDEX directory not found: {settings.router_index} "
            "(set LEGAL_DATA_ROOT or ROUTER_INDEX)"
        )
    if not settings.concepts_index.is_dir():
        raise ConfigError(
            f"CONCEPTS_INDEX directory not found: {settings.concepts_index} "
            "(set LEGAL_DATA_ROOT or CONCEPTS_INDEX)"
        )
    manifest = settings.store_dir / "corpus-manifest.json"
    if not manifest.is_file():
        raise ConfigError(f"STORE_DIR manifest not found: {manifest} (set STORE_DIR)")
    return settings


def validate_web_prereqs(web_dir: Path, *, npm_executable: str | None = None) -> str:
    """Verify npm and ``web/node_modules`` exist before launching ``--with-web``."""
    npm = npm_executable or shutil.which("npm")
    if not npm:
        raise ConfigError("npm not found on PATH; install Node >=22.12.0 to use --with-web")
    if not (web_dir / "package.json").is_file():
        raise ConfigError(f"web directory not found: {web_dir}")
    if not (web_dir / "node_modules").is_dir():
        raise ConfigError(
            f"web dependencies missing at {web_dir / 'node_modules'}; "
            f"run: npm --prefix {web_dir} ci"
        )
    return npm


def build_web_command(web_dir: Path, *, npm_executable: str | None = None) -> list[str]:
    """Return the npm command to launch the Vite dev server backed by the local engine."""
    npm = npm_executable or shutil.which("npm") or "npm"
    return [npm, "--prefix", str(web_dir), "run", "dev:engine"]


def build_uvicorn_command(
    port: int,
    *,
    python_executable: str | None = None,
    log_level: str = "info",
    limit_concurrency: int = 64,
) -> list[str]:
    """Return the container-style single-worker uvicorn command bound to 127.0.0.1."""
    return [
        python_executable or sys.executable,
        "-m",
        "uvicorn",
        "chapterverse.app:app",
        "--host",
        LOCAL_HOST,
        "--port",
        str(port),
        "--workers",
        "1",
        "--limit-concurrency",
        str(limit_concurrency),
        "--timeout-graceful-shutdown",
        "20",
        "--no-server-header",
        "--no-access-log",
        "--log-level",
        log_level,
    ]


def validate_host(host: str) -> None:
    """Refuse any bind host other than 127.0.0.1."""
    if host != LOCAL_HOST:
        raise ValueError(f"refusing to bind to {host!r}; only {LOCAL_HOST} is allowed")


def _terminate_proc(proc: Any) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=_STOP_WAIT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _run_with_web(
    *,
    uvicorn_cmd: list[str],
    web_cmd: list[str],
    env: dict[str, str],
    port: int,
    popen_factory: Callable[..., Any] | None = None,
) -> int:
    spawn = popen_factory or subprocess.Popen
    web_env = dict(env)
    web_env["CV_ENGINE"] = f"http://{LOCAL_HOST}:{port}"

    stop_requested = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True

    in_main_thread = threading.current_thread() is threading.main_thread()
    old_int = signal.getsignal(signal.SIGINT) if in_main_thread else None
    old_term = signal.getsignal(signal.SIGTERM) if in_main_thread else None
    if in_main_thread:
        signal.signal(signal.SIGINT, _on_signal)
        signal.signal(signal.SIGTERM, _on_signal)

    backend_proc: Any = None
    web_proc: Any = None
    try:
        backend_proc = spawn(uvicorn_cmd, env=env)
        web_proc = spawn(web_cmd, env=web_env)
        while not stop_requested:
            backend_rc = backend_proc.poll()
            web_rc = web_proc.poll()
            if backend_rc is not None:
                return int(backend_rc)
            if web_rc is not None:
                return int(web_rc)
            time.sleep(_POLL_INTERVAL_S)
    except KeyboardInterrupt:
        return 0
    finally:
        if web_proc is not None:
            _terminate_proc(web_proc)
        if backend_proc is not None:
            _terminate_proc(backend_proc)
        if in_main_thread and old_int is not None and old_term is not None:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
    return 0


def run_preview(
    *,
    host: str = LOCAL_HOST,
    port: int = DEFAULT_PORT,
    environ: Mapping[str, str] | None = None,
    env_file: Path | None = None,
    check_only: bool = False,
    with_web: bool = False,
    web_dir: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
    popen_factory: Callable[..., Any] | None = None,
) -> int:
    """Validate config, optionally run web UI alongside uvicorn, and launch."""
    validate_host(host)
    if not (1 <= port <= _MAX_PORT):
        raise ValueError(f"port must be between 1 and {_MAX_PORT}, got {port}")
    source = os.environ if environ is None else environ
    if environ is not None and "HOST" in environ and environ["HOST"] != LOCAL_HOST:
        validate_host(environ["HOST"])

    resolved_env_file = env_file
    if resolved_env_file is None:
        raw_env_file = source.get("CV_ENV_FILE", "").strip()
        if raw_env_file:
            resolved_env_file = Path(raw_env_file)

    env = build_preview_env(source, env_file=resolved_env_file)
    validate_preview_env(env)

    resolved_web_dir = (web_dir or DEFAULT_WEB_DIR).resolve()
    npm_exe: str | None = None
    if with_web:
        npm_exe = validate_web_prereqs(resolved_web_dir)

    if check_only:
        print("config ok", flush=True)
        return 0

    uvicorn_cmd = build_uvicorn_command(
        port,
        log_level=env.get("LOG_LEVEL", "info").lower(),
    )
    print(f"http://{LOCAL_HOST}:{port}", flush=True)

    if with_web:
        web_cmd = build_web_command(resolved_web_dir, npm_executable=npm_exe)
        return _run_with_web(
            uvicorn_cmd=uvicorn_cmd,
            web_cmd=web_cmd,
            env=env,
            port=port,
            popen_factory=popen_factory,
        )

    exec_fn = runner or subprocess.run
    result = exec_fn(uvicorn_cmd, env=env, check=False)
    return int(result.returncode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Chapter & Verse engine locally on 127.0.0.1.")
    parser.add_argument(
        "--host",
        default=LOCAL_HOST,
        help="Must be 127.0.0.1 (any other host is refused).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", str(DEFAULT_PORT))),
        help="TCP port to bind on 127.0.0.1 (default: 8000).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional external KEY=VALUE file (or set CV_ENV_FILE). Shell env overrides it.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate configuration and local artefact paths, then exit without starting.",
    )
    parser.add_argument(
        "--with-web",
        action="store_true",
        help="Also start Vite (npm --prefix web run dev:engine) against this engine.",
    )
    args = parser.parse_args(argv)
    try:
        return run_preview(
            host=args.host,
            port=args.port,
            env_file=args.env_file,
            check_only=args.check,
            with_web=args.with_web,
        )
    except (ValueError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
