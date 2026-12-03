"""Tests for web/mock/record_engine.py, scripts/dev_engine.py, and eval/web_smoke.py."""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from chapterverse.audit.policy import build_policy
from chapterverse.config import ConfigError
from chapterverse.contracts import (
    AnswerFactObject,
    ClarifyEvent,
    DoneEvent,
    LabelledCoordinate,
    ReceiptEvent,
    RefusalEvent,
    RouteEvent,
    Timings,
    encode_sse,
    sha256_hex,
)
from chapterverse.providers.presets import JUDGE_PRESET_NAME

REPO = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def record_engine_mod() -> ModuleType:
    return _load_module("test_record_engine_mod", REPO / "web" / "mock" / "record_engine.py")


@pytest.fixture(scope="module")
def dev_engine_mod() -> ModuleType:
    return _load_module("test_dev_engine_mod", REPO / "scripts" / "dev_engine.py")


@pytest.fixture(scope="module")
def web_smoke_mod() -> ModuleType:
    return _load_module("test_web_smoke_mod", REPO / "eval" / "web_smoke.py")


# ---------------------------------------------------------------------------- R1 record_engine.py


def test_record_engine_clean_env_strips_db_and_modal(record_engine_mod: ModuleType) -> None:
    raw_env = {
        "PATH": "/usr/bin",
        "DATABASE_URL": "postgres://user:secret@host/db",
        "MODAL_URL": "https://example.modal.run",
        "MODAL_API_KEY": "modal-secret",
        "MODAL_MASK_PROCESSOR": "/var/lib/mask.txt",
        "MODAL_TOKENIZER_JSON": "/var/lib/tok.json",
        "GEN_PROVIDERS": "groq,cloudflare,modal",
        "JUDGE_PROVIDERS": "modal",
        "GROQ_API_KEY": "gsk_test",
    }
    cleaned = record_engine_mod.clean_env(raw_env)
    assert "DATABASE_URL" not in cleaned
    assert not any(k.startswith("MODAL_") for k in cleaned)
    assert cleaned["GEN_PROVIDERS"] == "groq,cloudflare"
    assert cleaned["JUDGE_PROVIDERS"] == "groq,cloudflare"
    assert cleaned["DAILY_ASK_CAP"] == "0"
    assert cleaned["GROQ_API_KEY"] == "gsk_test"


def test_record_engine_records_with_fake_runtime(
    record_engine_mod: ModuleType, tmp_path: Path
) -> None:
    policy = build_policy(JUDGE_PRESET_NAME)
    calls: list[str] = []
    sleeps: list[float] = []
    shutdown_called = False

    class FakePipeline:
        def __init__(self) -> None:
            self.policy = policy

        def run(self, request: Any, emit: Any) -> None:
            calls.append(request.query)
            emit(
                RouteEvent(
                    status="ROUTE_AMBIGUOUS",
                    next_action="ASK_USER",
                    coordinates=(),
                    corrections=(),
                    messages=(),
                    index_snapshot="2026-09-28",
                )
            )
            emit(
                ClarifyEvent(
                    question="Which one?",
                    candidates=(
                        LabelledCoordinate(
                            coordinate="uk/ukpga/1980/58/s2",
                            label="s.2 Limitation Act 1980",
                        ),
                    ),
                )
            )
            emit(
                DoneEvent(
                    timings=Timings(
                        first_source_ms=10.0,
                        first_sentence_ms=None,
                        total_ms=25.0,
                    )
                )
            )

    def fake_shutdown() -> None:
        nonlocal shutdown_called
        shutdown_called = True

    seen_envs: list[dict[str, str]] = []

    def fake_factory(env: dict[str, str]) -> Any:
        seen_envs.append(env)
        return SimpleNamespace(pipeline=FakePipeline(), shutdown=fake_shutdown)

    fixed_now = datetime(2026, 11, 25, 10, 0, 0, tzinfo=UTC)
    index = record_engine_mod.record_all(
        pace=15.0,
        out_dir=tmp_path,
        environ={"DATABASE_URL": "postgres://x", "MODAL_URL": "https://m"},
        runtime_factory=fake_factory,
        sleep=sleeps.append,
        now_utc=lambda: fixed_now,
    )

    assert shutdown_called is True
    assert len(seen_envs) == 1
    assert "DATABASE_URL" not in seen_envs[0]
    assert "MODAL_URL" not in seen_envs[0]

    expected_names = [q.name for q in record_engine_mod.QUESTIONS]
    assert list(index.keys()) == expected_names
    assert len(calls) == len(expected_names)
    assert sleeps == [15.0] * (len(expected_names) - 1)

    written_index = json.loads((tmp_path / "index.json").read_text(encoding="utf-8"))
    assert written_index == index
    for name in expected_names:
        entry = written_index[name]
        assert entry["recorded_at"] == "2026-11-25T10:00:00Z"
        assert entry["policy_hash"] == policy.policy_hash
        sse_path = tmp_path / f"{name}.sse"
        assert sse_path.is_file()
        expected_sse = (
            encode_sse(
                RouteEvent(
                    status="ROUTE_AMBIGUOUS",
                    next_action="ASK_USER",
                    coordinates=(),
                    corrections=(),
                    messages=(),
                    index_snapshot="2026-09-28",
                )
            )
            + encode_sse(
                ClarifyEvent(
                    question="Which one?",
                    candidates=(
                        LabelledCoordinate(
                            coordinate="uk/ukpga/1980/58/s2",
                            label="s.2 Limitation Act 1980",
                        ),
                    ),
                )
            )
            + encode_sse(
                DoneEvent(
                    timings=Timings(first_source_ms=10.0, first_sentence_ms=None, total_ms=25.0)
                )
            )
        )
        assert sse_path.read_bytes() == expected_sse


def test_record_engine_only_updates_single_entry(
    record_engine_mod: ModuleType, tmp_path: Path
) -> None:
    policy = build_policy(JUDGE_PRESET_NAME)
    (tmp_path / "index.json").write_text(
        json.dumps({"tort": {"question": "old", "recorded_at": "old", "policy_hash": "old"}}),
        encoding="utf-8",
    )

    class FakePipeline:
        def __init__(self) -> None:
            self.policy = policy

        def run(self, request: Any, emit: Any) -> None:
            emit(
                RouteEvent(
                    status="ROUTE_OUT_OF_COVERAGE",
                    next_action="DECLARE_OUT_OF_COVERAGE",
                    coordinates=(),
                    corrections=(),
                    messages=(),
                    index_snapshot="2026-09-28",
                )
            )
            emit(
                RefusalEvent(
                    kind="ROUTE_OUT_OF_COVERAGE",
                    message="Outside coverage.",
                    suggestions=(),
                    snapshot="2026-09-28",
                    link=None,
                )
            )
            fact = AnswerFactObject(
                query_sha256=sha256_hex(request.query),
                route_status="ROUTE_OUT_OF_COVERAGE",
                coordinates=(),
                passages={},
                version_dates={},
                spans={},
                sentences=(),
                corpus_id="fake",
                calls=(),
                policy_hash=policy.policy_hash,
                mode="refusal",
            )
            emit(ReceiptEvent(answer_id=fact.answer_id, fact=fact))
            emit(
                DoneEvent(
                    timings=Timings(first_source_ms=None, first_sentence_ms=None, total_ms=5.0)
                )
            )

    sleeps: list[float] = []
    index = record_engine_mod.record_all(
        only="era-124",
        pace=20.0,
        out_dir=tmp_path,
        environ={},
        runtime_factory=lambda _env: SimpleNamespace(
            pipeline=FakePipeline(), shutdown=lambda: None
        ),
        sleep=sleeps.append,
    )

    assert sleeps == []
    assert "tort" in index
    assert "era-124" in index
    assert (tmp_path / "era-124.sse").is_file()

    with pytest.raises(ValueError, match="unknown scenario"):
        record_engine_mod.record_all(
            only="nonexistent",
            out_dir=tmp_path,
            environ={},
            runtime_factory=lambda _env: SimpleNamespace(
                pipeline=FakePipeline(), shutdown=lambda: None
            ),
        )


# ---------------------------------------------------------------------------- R3 dev_engine.py


def _make_local_corpus(root: Path, *, with_optional: bool = False) -> tuple[Path, Path]:
    data_root = root / "data"
    (data_root / "index").mkdir(parents=True, exist_ok=True)
    (data_root / "concepts").mkdir(parents=True, exist_ok=True)
    artefacts = root / "artefacts"
    store_dir = artefacts / "store"
    store_dir.mkdir(parents=True, exist_ok=True)
    (store_dir / "corpus-manifest.json").write_text("{}", encoding="utf-8")
    if with_optional:
        (artefacts / "symspell").mkdir(parents=True, exist_ok=True)
        (artefacts / "symspell" / "dictionary.txt").write_text("act 1\n", encoding="utf-8")
        (artefacts / "dense" / "index").mkdir(parents=True, exist_ok=True)
        (artefacts / "dense" / "index" / "dense-manifest.json").write_text("{}", encoding="utf-8")
        (artefacts / "models").mkdir(parents=True, exist_ok=True)
        (artefacts / "models" / "models-manifest.json").write_text("{}", encoding="utf-8")
        (artefacts / "clarify").mkdir(parents=True, exist_ok=True)
        (artefacts / "clarify" / "clarify_prior.json").write_text("{}", encoding="utf-8")
        (artefacts / "pit").mkdir(parents=True, exist_ok=True)
        (artefacts / "pit" / "limits.json").write_text("{}", encoding="utf-8")
    return data_root, store_dir


def test_dev_engine_refuses_non_loopback_host(dev_engine_mod: ModuleType) -> None:
    with pytest.raises(ValueError, match=r"127\.0\.0\.1"):
        dev_engine_mod.run_preview(host="0.0.0.0")  # noqa: S104
    assert dev_engine_mod.main(["--host", "0.0.0.0"]) == 2  # noqa: S104


def test_dev_engine_strips_db_modal_and_runs_single_worker_uvicorn(
    dev_engine_mod: ModuleType, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    data_root, store_dir = _make_local_corpus(tmp_path)
    recorded: dict[str, Any] = {}

    def fake_runner(cmd: list[str], *, env: dict[str, str], check: bool) -> Any:
        recorded["cmd"] = cmd
        recorded["env"] = env
        recorded["check"] = check
        return SimpleNamespace(returncode=0)

    rc = dev_engine_mod.run_preview(
        host="127.0.0.1",
        port=8123,
        environ={
            "PATH": "/usr/bin",
            "LEGAL_DATA_ROOT": str(data_root),
            "STORE_DIR": str(store_dir),
            "DATABASE_URL": "postgres://user:pass@host/db",
            "MODAL_URL": "https://modal.example",
            "MODAL_API_KEY": "secret",
            "MODAL_MASK_PROCESSOR": "/var/lib/mask.txt",
            "MODAL_TOKENIZER_JSON": "/var/lib/tok.json",
            "REQUIRE_ACCESS_HEADERS": "1",
            "GEN_PROVIDERS": "groq,cloudflare,vercel,gemini,modal",
            "JUDGE_PROVIDERS": "modal",
            "GROQ_API_KEY": "gsk_test",
        },
        runner=fake_runner,
    )

    assert rc == 0
    out = capsys.readouterr().out
    assert "http://127.0.0.1:8123" in out

    cmd = recorded["cmd"]
    assert "uvicorn" in cmd
    assert "chapterverse.app:app" in cmd
    assert cmd[cmd.index("--host") + 1] == "127.0.0.1"
    assert cmd[cmd.index("--port") + 1] == "8123"
    assert cmd[cmd.index("--workers") + 1] == "1"

    env = recorded["env"]
    assert "DATABASE_URL" not in env
    assert not any(k.startswith("MODAL_") for k in env)
    assert env["REQUIRE_ACCESS_HEADERS"] == "0"
    assert env["DAILY_ASK_CAP"] == "0"
    assert env["GEN_PROVIDERS"] == "groq,cloudflare,vercel,gemini"
    assert env["JUDGE_PROVIDERS"] == "groq,cloudflare"


def test_dev_engine_fails_before_start_on_missing_paths_or_env_file(
    dev_engine_mod: ModuleType, tmp_path: Path
) -> None:
    called = False

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        return SimpleNamespace(returncode=0)

    with pytest.raises(ConfigError, match="LEGAL_DATA_ROOT"):
        dev_engine_mod.run_preview(environ={}, runner=fail_if_called)

    data_root, store_dir = _make_local_corpus(tmp_path)
    missing_root = tmp_path / "missing_data"
    with pytest.raises(ConfigError, match="ROUTER_INDEX"):
        dev_engine_mod.run_preview(
            environ={"LEGAL_DATA_ROOT": str(missing_root), "STORE_DIR": str(store_dir)},
            runner=fail_if_called,
        )

    (data_root / "concepts").rmdir()
    with pytest.raises(ConfigError, match="CONCEPTS_INDEX"):
        dev_engine_mod.run_preview(
            environ={"LEGAL_DATA_ROOT": str(data_root), "STORE_DIR": str(store_dir)},
            runner=fail_if_called,
        )

    (data_root / "concepts").mkdir()
    (store_dir / "corpus-manifest.json").unlink()
    with pytest.raises(ConfigError, match="STORE_DIR"):
        dev_engine_mod.run_preview(
            environ={"LEGAL_DATA_ROOT": str(data_root), "STORE_DIR": str(store_dir)},
            runner=fail_if_called,
        )

    with pytest.raises(ConfigError, match="env file not found"):
        dev_engine_mod.run_preview(
            environ={},
            env_file=tmp_path / "missing.env",
            runner=fail_if_called,
        )

    assert not called


def test_dev_engine_loads_external_env_file_and_autowires_artefacts(
    dev_engine_mod: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_root, store_dir = _make_local_corpus(tmp_path, with_optional=True)
    env_file = tmp_path / "local.env"
    env_file.write_text(
        "\n".join(
            [
                "# comment",
                f'LEGAL_DATA_ROOT="{data_root}"',
                f"export STORE_DIR='{store_dir}'",
                "GROQ_API_KEY=gsk_from_file",
                "DATABASE_URL=postgres://should:strip@host/db",
                "MODAL_API_KEY=modal_should_strip",
                "VERCEL_MODEL=alibaba/qwen3.5-flash",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    recorded: dict[str, Any] = {}

    def fake_runner(cmd: list[str], *, env: dict[str, str], check: bool) -> Any:
        recorded["cmd"] = cmd
        recorded["env"] = env
        return SimpleNamespace(returncode=0)

    rc = dev_engine_mod.run_preview(
        environ={"GROQ_API_KEY": "gsk_from_shell"},
        env_file=env_file,
        runner=fake_runner,
    )
    assert rc == 0
    env = recorded["env"]
    assert env["GROQ_API_KEY"] == "gsk_from_shell"
    assert env["VERCEL_MODEL"] == "alibaba/qwen3.5-flash"
    assert "DATABASE_URL" not in env
    assert "MODAL_API_KEY" not in env
    assert env["SYMSPELL_DICT"].endswith("symspell/dictionary.txt")
    assert env["DENSE_DIR"].endswith("dense/index")
    assert env["DENSE_MODEL_DIR"].endswith("models")
    assert env["CLARIFY_PRIOR_PATH"].endswith("clarify/clarify_prior.json")
    assert env["PIT_LIMITS_PATH"].endswith("pit/limits.json")

    # --check returns 0 without running uvicorn
    called_check = False

    def fail_runner(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called_check
        called_check = True
        return SimpleNamespace(returncode=0)

    assert (
        dev_engine_mod.run_preview(
            environ={}, env_file=env_file, check_only=True, runner=fail_runner
        )
        == 0
    )
    assert "config ok" in capsys.readouterr().out
    assert not called_check

    # Bad env line never leaks the value
    bad_env = tmp_path / "bad.env"
    bad_env.write_text("BAD LINE SECRET_VALUE_XYZ\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        dev_engine_mod.load_env_file(bad_env)
    assert "SECRET_VALUE_XYZ" not in str(exc_info.value)


def test_dev_engine_with_web_validates_and_spawns_both(
    dev_engine_mod: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root, store_dir = _make_local_corpus(tmp_path)
    web_dir = tmp_path / "web"
    web_dir.mkdir()
    (web_dir / "package.json").write_text('{"name":"web"}', encoding="utf-8")

    monkeypatch.setattr(dev_engine_mod.shutil, "which", lambda _name: "/usr/local/bin/npm")

    # Fails before spawning uvicorn when node_modules is missing
    with pytest.raises(ConfigError, match="node_modules"):
        dev_engine_mod.run_preview(
            environ={"LEGAL_DATA_ROOT": str(data_root), "STORE_DIR": str(store_dir)},
            with_web=True,
            web_dir=web_dir,
        )

    (web_dir / "node_modules").mkdir()
    spawned: list[tuple[list[str], dict[str, str]]] = []

    class FakeProc:
        def __init__(self, cmd: list[str], env: dict[str, str]) -> None:
            self.cmd = cmd
            self.env = env
            self.terminated = False
            self._polls = 0

        def poll(self) -> int | None:
            self._polls += 1
            return 0 if self._polls >= 1 else None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 0

        def kill(self) -> None:
            self.terminated = True

    procs: list[FakeProc] = []

    def fake_popen(cmd: list[str], *, env: dict[str, str]) -> FakeProc:
        spawned.append((cmd, env))
        proc = FakeProc(cmd, env)
        procs.append(proc)
        return proc

    rc = dev_engine_mod.run_preview(
        port=8124,
        environ={"LEGAL_DATA_ROOT": str(data_root), "STORE_DIR": str(store_dir)},
        with_web=True,
        web_dir=web_dir,
        popen_factory=fake_popen,
    )
    assert rc == 0
    assert len(spawned) == 2
    assert "uvicorn" in spawned[0][0]
    assert spawned[1][0] == [
        "/usr/local/bin/npm",
        "--prefix",
        str(web_dir.resolve()),
        "run",
        "dev:engine",
    ]
    assert spawned[1][1]["CV_ENGINE"] == "http://127.0.0.1:8124"


# ---------------------------------------------------------------------------- R4 deploy.sh


def _run_deploy(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    run_env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}
    if env:
        run_env.update(env)
    return subprocess.run(  # noqa: S603
        ["/bin/bash", str(REPO / "deploy" / "deploy.sh"), *args],
        cwd=REPO,
        env=run_env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_deploy_sh_check_env_rejects_missing_and_template_and_never_leaks_secrets(
    tmp_path: Path,
) -> None:
    missing = _run_deploy("check-env", "--env-dir", str(tmp_path / "missing"))
    assert missing.returncode != 0
    assert "engine.env" in missing.stderr

    env_dir = tmp_path / "env"
    env_dir.mkdir()
    template = (REPO / "deploy" / "engine.env.example").read_text(encoding="utf-8")
    (env_dir / "engine.env").write_text(template, encoding="utf-8")
    tmpl_res = _run_deploy("check-env", "--env-dir", str(env_dir))
    assert tmpl_res.returncode != 0
    assert "HF_DATASET" in tmpl_res.stderr
    assert "HF_REVISION" in tmpl_res.stderr
    assert "CAP_SALT" in tmpl_res.stderr

    # Secret value must not appear in stderr when CAP_SALT is too short
    secret_val = "TOP_SECRET_SHORT_SALT"
    (env_dir / "engine.env").write_text(
        "\n".join(
            [
                "HF_DATASET=azterizm/chapter-and-verse-artefacts",
                f"HF_REVISION={'a' * 40}",
                "DAILY_ASK_CAP=10",
                f"CAP_SALT={secret_val}",
                "DATABASE_URL=postgres://USER:PASSWORD@HOST:5432/DBNAME?sslmode=require",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    short_salt = _run_deploy("check-env", "--env-dir", str(env_dir))
    assert short_salt.returncode != 0
    assert "CAP_SALT" in short_salt.stderr
    assert "DATABASE_URL" in short_salt.stderr
    assert secret_val not in short_salt.stderr
    assert secret_val not in short_salt.stdout

    # Valid with DAILY_ASK_CAP=0, fails --tunnel when cloudflared.env is missing
    (env_dir / "engine.env").write_text(
        "\n".join(
            [
                "HF_DATASET=azterizm/chapter-and-verse-artefacts",
                f"HF_REVISION={'b' * 40}",
                "DAILY_ASK_CAP=0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ok_no_tunnel = _run_deploy("check-env", "--env-dir", str(env_dir))
    assert ok_no_tunnel.returncode == 0, ok_no_tunnel.stderr

    bad_tunnel = _run_deploy("check-env", "--env-dir", str(env_dir), "--tunnel")
    assert bad_tunnel.returncode != 0
    assert "cloudflared.env" in bad_tunnel.stderr

    (env_dir / "cloudflared.env").write_text("TUNNEL_TOKEN=tok_secret_value\n", encoding="utf-8")
    ok_tunnel = _run_deploy("check-env", "--env-dir", str(env_dir), "--tunnel")
    assert ok_tunnel.returncode == 0, ok_tunnel.stderr


def test_deploy_sh_engine_web_and_oracle_preflight(tmp_path: Path) -> None:
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    (env_dir / "engine.env").write_text(
        "\n".join(
            [
                "HF_DATASET=azterizm/chapter-and-verse-artefacts",
                f"HF_REVISION={'c' * 40}",
                f"CAP_SALT={'s' * 32}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (env_dir / "cloudflared.env").write_text("TUNNEL_TOKEN=tok123\n", encoding="utf-8")

    missing_ram = _run_deploy(
        "engine", "--env-dir", str(env_dir), "--ram-dir", str(tmp_path / "no-ram"), "--dry-run"
    )
    assert missing_ram.returncode != 0
    assert "RAM_DIR" in missing_ram.stderr

    ram_dir = tmp_path / "ram"
    ram_dir.mkdir()
    ok_engine = _run_deploy(
        "engine", "--env-dir", str(env_dir), "--ram-dir", str(ram_dir), "--tunnel", "--dry-run"
    )
    assert ok_engine.returncode == 0, ok_engine.stderr
    assert "docker compose" in ok_engine.stdout
    assert "deploy/compose.yml" in ok_engine.stdout
    assert "--profile tunnel" in ok_engine.stdout

    missing_site_key = _run_deploy("web", "--dry-run")
    assert missing_site_key.returncode != 0
    assert "VITE_TURNSTILE_SITE_KEY" in missing_site_key.stderr

    missing_repo = _run_deploy("oracle", "--dry-run")
    assert missing_repo.returncode != 0
    assert "REPO_URL" in missing_repo.stderr

    placeholder_repo = _run_deploy(
        "oracle", "--dry-run", env={"REPO_URL": "https://github.com/OWNER/chapter-and-verse.git"}
    )
    assert placeholder_repo.returncode != 0
    assert "OWNER" in placeholder_repo.stderr

    ok_oracle = _run_deploy(
        "oracle",
        "--dry-run",
        "--tunnel-token-stdin",
        env={"REPO_URL": "https://github.com/azterizm/chapter-and-verse.git"},
    )
    assert ok_oracle.returncode == 0, ok_oracle.stderr
    assert "deploy/oracle/setup.sh" in ok_oracle.stdout
    assert "--tunnel-token-stdin" in ok_oracle.stdout


# ---------------------------------------------------------------------------- R4 web_smoke.py


def test_web_smoke_imports_nothing_from_chapterverse(web_smoke_mod: ModuleType) -> None:
    source = (REPO / "eval" / "web_smoke.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("chapterverse")
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith("chapterverse")

    assert web_smoke_mod.VIEWPORT_WIDTHS == (1280, 768, 360)
    assert web_smoke_mod.COLOR_SCHEMES == ("light", "dark")
    assert web_smoke_mod.is_csp_violation("Refused to load script")
    assert not web_smoke_mod.is_csp_violation("normal log line")
