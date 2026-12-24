import importlib.util
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(rel_path: str, mod_name: str):
    path = REPO_ROOT / rel_path
    assert path.is_file(), f"Missing module: {path}"
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_laya_daemon(tree: str):
    return _load_module(f"{tree}/scripts/laya_daemon.py", f"laya_daemon_{tree.strip('.')}")


def _load_decision_router(tree: str = "core_framework"):
    return _load_module(f"{tree}/scripts/decision_router.py", f"decision_router_{tree.strip('.')}")


class _FakeLayaAgent:
    """Deterministic fake Laya Agent for fast unit and HTTP daemon testing (LCOM4 <= 2)."""

    def __init__(self, noul_map: dict[str, float] | None = None, choice: str = "mode_3", conf: float = 0.91):
        self.noul_map = noul_map or {}
        self.choice = choice
        self.conf = conf

    def predict(self, state: str, questions: dict[str, dict[str, object]]) -> dict[str, object]:
        answers: dict[str, dict[str, object]] = {}
        for qname, qdef in questions.items():
            qtype = str(qdef.get("type", "noul"))
            if qtype == "choice":
                answers[qname] = {
                    "type": "choice",
                    "choice": self.choice,
                    "answer_confidence": self.conf,
                    "probabilities": {self.choice: self.conf},
                }
            else:
                score = float(self.noul_map.get(qname, 0.5))
                for skill_key, val in self.noul_map.items():
                    if skill_key in qname or skill_key.replace("-", "_") in qname:
                        score = float(val)
                        break
                answers[qname] = {"type": "noul", "noul": score, "confidence": score}
        return {"model": "fake-laya", "answers": answers, "state_len": len(str(state))}


class _NonLayaHealthHandler(BaseHTTPRequestHandler):
    """Simulates a non-Laya service (e.g., Hermes Hlas) occupying a loopback port."""

    def do_GET(self):
        body = json.dumps({"status": "ok", "stt": "faster-whisper-large-v3-turbo"}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def _http_json(method: str, url: str, payload: dict[str, object] | None = None, timeout: float = 2.0) -> tuple[int, dict[str, object]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return int(err.code), json.loads(err.read().decode("utf-8"))


# --- M1: GPU-First / CPU-Fallback Device Selection & Agent Load Fallback ---


@pytest.mark.parametrize("tree", ["core_framework", ".antigravity"])
def test_m1_select_laya_runtime_device_gpu_and_cpu_fallback(tree: str):
    ld = _load_laya_daemon(tree)

    rtx4090_csv = "NVIDIA GeForce RTX 4090, 24564, 21800, 8.9\n"
    gtx1060_csv = "NVIDIA GeForce GTX 1060 3GB, 3072, 607, 6.1\n"

    # 1. GPU selected ONLY when VRAM/compute_cap pass AND cuda_available=True AND prefer_gpu=True
    sel_cuda = ld.select_laya_runtime_device(
        {"prefer_gpu": True, "cpu_threads": 12, "flush_denormal": True},
        cuda_available=True,
        nvidia_smi_output=rtx4090_csv,
    )
    assert sel_cuda["device"] == "cuda"
    assert sel_cuda["reason"] == "sufficient_vram"

    # 2. Insufficient VRAM / Pascal falls back to CPU even when cuda_available=True
    sel_low_vram = ld.select_laya_runtime_device(
        {"prefer_gpu": True, "cpu_threads": 8, "flush_denormal": True},
        cuda_available=True,
        nvidia_smi_output=gtx1060_csv,
    )
    assert sel_low_vram["device"] == "cpu"
    assert sel_low_vram["cpu_threads"] == 8
    assert sel_low_vram["flush_denormal"] is True

    # 3. CPU-only PyTorch (cuda_available=False) falls back to CPU even with RTX 4090
    sel_no_cuda = ld.select_laya_runtime_device(
        {"prefer_gpu": True, "cpu_threads": 12, "flush_denormal": True},
        cuda_available=False,
        nvidia_smi_output=rtx4090_csv,
    )
    assert sel_no_cuda["device"] == "cpu"
    assert "cuda" in str(sel_no_cuda["reason"]).lower()

    # 4. prefer_gpu=False forces CPU even when GPU + CUDA are present
    sel_pref_cpu = ld.select_laya_runtime_device(
        {"prefer_gpu": False, "cpu_threads": 6, "flush_denormal": False},
        cuda_available=True,
        nvidia_smi_output=rtx4090_csv,
    )
    assert sel_pref_cpu["device"] == "cpu"
    assert sel_pref_cpu["reason"] == "prefer_gpu_disabled"
    assert sel_pref_cpu["cpu_threads"] == 6
    assert sel_pref_cpu["flush_denormal"] is False


@pytest.mark.parametrize("tree", ["core_framework", ".antigravity"])
def test_m1_load_laya_agent_with_cuda_oom_fallback(tree: str):
    ld = _load_laya_daemon(tree)
    rtx4090_csv = "NVIDIA GeForce RTX 4090, 24564, 21800, 8.9\n"
    attempted_devices: list[str] = []
    fake_agent = _FakeLayaAgent()

    def _oom_then_cpu_factory(snap_or_id: str, *, subfolder: str | None = None, device: str = "cpu"):
        attempted_devices.append(device)
        if device == "cuda":
            raise RuntimeError("CUDA out of memory")
        return fake_agent

    dev, loaded_agent, reason = ld.load_laya_agent_with_fallback(
        {"prefer_gpu": True, "cpu_threads": 12, "flush_denormal": True},
        agent_factory=_oom_then_cpu_factory,
        cuda_available=True,
        nvidia_smi_output=rtx4090_csv,
    )
    assert attempted_devices == ["cuda", "cpu"]
    assert dev == "cpu"
    assert loaded_agent is fake_agent
    assert reason == "cuda_load_failed_cpu_fallback"

    # Successful CUDA load returns cuda without falling back
    cuda_attempts: list[str] = []

    def _cuda_ok_factory(snap_or_id: str, *, subfolder: str | None = None, device: str = "cpu"):
        cuda_attempts.append(device)
        return fake_agent

    dev_ok, _, reason_ok = ld.load_laya_agent_with_fallback(
        {"prefer_gpu": True},
        agent_factory=_cuda_ok_factory,
        cuda_available=True,
        nvidia_smi_output=rtx4090_csv,
    )
    assert cuda_attempts == ["cuda"]
    assert dev_ok == "cuda"
    assert reason_ok == "cuda_loaded"

    # Torch CPU configuration & sibling spec boundary guards
    with mock.patch("torch.set_flush_denormal") as m_flush, mock.patch("torch.set_num_threads") as m_threads:
        ld._configure_cpu_torch(0, False)
        m_flush.assert_not_called()
        m_threads.assert_not_called()
        ld._configure_cpu_torch(6, True)
        m_flush.assert_called_once_with(True)
        m_threads.assert_called_once_with(6)

    with mock.patch("importlib.util.spec_from_file_location", return_value=None):
        with mock.patch.dict("sys.modules", {"decision_router": None}):
            assert ld._load_sibling_decision_router() is None


# --- M2: Strict Laya /health Identity Check vs Port Collision & HTTP Daemon Contract ---


@pytest.mark.parametrize("tree", ["core_framework", ".antigravity"])
def test_m2_strict_health_identity_rejects_non_laya_and_accepts_laya_daemon(tree: str):
    ld = _load_laya_daemon(tree)
    dr = _load_decision_router(tree)

    # Loopback enforcement negative test
    with pytest.raises(ValueError):
        ld.LayaDaemonServer(host="0.0.0.0", port=0)

    # 1. Non-Laya HTTP server (simulating Hermes Hlas on 8765) -> MUST be rejected
    non_laya_srv = ThreadingHTTPServer(("127.0.0.1", 0), _NonLayaHealthHandler)
    non_laya_port = non_laya_srv.server_address[1]
    t = threading.Thread(target=non_laya_srv.serve_forever, daemon=True)
    t.start()
    try:
        non_laya_router = dr.DecisionRouter(
            server_url=f"http://127.0.0.1:{non_laya_port}",
            enable_inproc=False,
            config={"enabled": True, "use_daemon": True, "auto_start_daemon": False},
        )
        pf = non_laya_router.preflight()
        assert pf["laya_server_reachable"] is False
        assert pf["active_backend"] == "system1_calibrated_fallback"
        assert ld.probe_laya_health(f"http://127.0.0.1:{non_laya_port}") is None
    finally:
        non_laya_srv.shutdown()
        non_laya_srv.server_close()

    # 2. Real LayaDaemonServer -> warming up returns ready=False & /predict 503, then ready=True & /predict 200
    gate = threading.Event()
    fake_agent = _FakeLayaAgent(choice="mode_3", conf=0.92)

    def _delayed_loader():
        gate.wait(timeout=2.0)
        return ("cpu", fake_agent, "cpu_loaded")

    daemon = ld.LayaDaemonServer(
        host="127.0.0.1",
        port=0,
        config={"preferred_checkpoint": "multilingual"},
        agent_loader=_delayed_loader,
    )
    bound_port = daemon.start(background_load=True)
    try:
        base_url = f"http://127.0.0.1:{bound_port}"
        st_h, body_h = _http_json("GET", f"{base_url}/health")
        assert st_h == 200
        assert body_h["service"] == "antigravity-laya-daemon"
        assert body_h["ready"] is False

        st_p_503, body_p_503 = _http_json(
            "POST",
            f"{base_url}/predict",
            {"text": "test", "questions": {"q1": {"type": "noul", "instructions": "test?"}}},
        )
        assert st_p_503 == 503
        assert "error" in body_p_503

        gate.set()
        assert daemon.wait_until_ready(timeout_sec=3.0) is True

        st_h2, body_h2 = _http_json("GET", f"{base_url}/health")
        assert st_h2 == 200
        assert body_h2["service"] == "antigravity-laya-daemon"
        assert body_h2["ready"] is True
        assert body_h2["device"] == "cpu"

        laya_router = dr.DecisionRouter(
            server_url=base_url,
            enable_inproc=False,
            config={"enabled": True, "use_daemon": True, "auto_start_daemon": False, "daemon_timeout_sec": 1.8},
        )
        pf_ok = laya_router.preflight()
        assert pf_ok["laya_server_reachable"] is True
        assert pf_ok["active_backend"] == "laya_daemon"

        # Invalid payload -> 400
        st_bad, _ = _http_json("POST", f"{base_url}/predict", {"text": "missing questions"})
        assert st_bad == 400

        # Valid payload -> 200 with device field
        st_ok, body_ok = _http_json(
            "POST",
            f"{base_url}/predict",
            {"text": "Build API", "questions": {"q1": {"type": "noul", "instructions": "API?"}}},
        )
        assert st_ok == 200
        assert body_ok["device"] == "cpu"
        assert "answers" in body_ok

        # Shutdown endpoint stops cleanly
        st_sd, body_sd = _http_json("POST", f"{base_url}/shutdown", {})
        assert st_sd == 200
        assert body_sd["status"] == "stopping"
    finally:
        gate.set()
        daemon.stop()


# --- M3: DecisionRouter.select_skills() Laya Semantic noul Reranking ---


def test_m3_select_skills_laya_noul_reranking_and_fail_open():
    ld = _load_laya_daemon("core_framework")
    dr = _load_decision_router("core_framework")

    fake_agent = _FakeLayaAgent(
        noul_map={
            "fastapi-pro": 0.85,
            "postgres-best-practices": 0.72,
            "react-patterns": 0.10,
            "risk-metrics-calculation": 0.02,
            "context-hub": 0.12,
        }
    )
    daemon = ld.LayaDaemonServer(
        host="127.0.0.1",
        port=0,
        agent_loader=lambda: ("cpu", fake_agent, "cpu_loaded"),
    )
    port = daemon.start(background_load=False)
    try:
        base_url = f"http://127.0.0.1:{port}"
        router = dr.DecisionRouter(
            server_url=base_url,
            enable_inproc=False,
            config={"enabled": True, "use_daemon": True, "auto_start_daemon": False, "daemon_timeout_sec": 1.8},
        )
        prompt = "Refactor FastAPI endpoint with PostgreSQL, low risk hook state"
        selected = router.select_skills(prompt, max_skills=8)
        assert 1 <= len(selected) <= 8
        assert selected[0] == "fastapi-pro"
        assert "postgres-best-practices" in selected
        # Low-noul weak matches without strong anchors are pruned
        assert "react-patterns" not in selected
        assert "risk-metrics-calculation" not in selected
        assert "context-hub" not in selected
    finally:
        daemon.stop()

    # Fail-open when daemon is offline
    offline_router = dr.DecisionRouter(
        server_url=f"http://127.0.0.1:{port}",
        enable_inproc=False,
        config={"enabled": True, "use_daemon": True, "auto_start_daemon": False, "daemon_timeout_sec": 0.15},
    )
    offline_skills = offline_router.select_skills("Refactor FastAPI endpoint with PostgreSQL migration", max_skills=8)
    assert "fastapi-pro" in offline_skills
    assert "postgres-best-practices" in offline_skills
    assert len(offline_skills) <= 8


# --- M4: Single-Instance Detached Auto-Start Guard ---


@pytest.mark.parametrize("tree", ["core_framework", ".antigravity"])
def test_m4_auto_start_single_instance_and_pytest_guards(tree: str, tmp_path: Path):
    ld = _load_laya_daemon(tree)
    dr = _load_decision_router(tree)
    state_file = tmp_path / ".asw-laya-daemon.json"
    fake_script = tmp_path / "laya_daemon.py"
    fake_script.write_text("# daemon\n", encoding="utf-8")

    # Reserve an unbound loopback port
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]
    url = f"http://127.0.0.1:{unused_port}"

    spawn_calls: list[list[str]] = []

    class _FakeProc:
        pid = 424242

    def _fake_spawner(cmd, **kwargs):
        spawn_calls.append(list(cmd))
        return _FakeProc()

    # 1. Under PYTEST_CURRENT_TEST without allow_in_pytest=True -> MUST NOT spawn
    res_pytest = ld.ensure_daemon_running(
        url,
        state_file=state_file,
        script_path=fake_script,
        allow_in_pytest=False,
        spawner=_fake_spawner,
    )
    assert res_pytest["started"] is False
    assert res_pytest["reason"] == "suppressed_in_pytest"
    assert len(spawn_calls) == 0

    # 2. ASW_LAYA_AUTOSTART=0 -> MUST NOT spawn even when allow_in_pytest=True
    with mock.patch.dict("os.environ", {"ASW_LAYA_AUTOSTART": "0"}, clear=False):
        res_env_off = ld.ensure_daemon_running(
            url,
            state_file=state_file,
            script_path=fake_script,
            allow_in_pytest=True,
            spawner=_fake_spawner,
        )
        assert res_env_off["started"] is False
        assert res_env_off["reason"] == "autostart_disabled_env"
        assert len(spawn_calls) == 0

    # 3. auto_start_daemon=False via DecisionRouter -> MUST NOT spawn
    router_no_auto = dr.DecisionRouter(
        server_url=url,
        enable_inproc=False,
        config={"enabled": True, "use_daemon": True, "auto_start_daemon": False},
    )
    res_cfg_off = router_no_auto.ensure_laya_daemon_started(
        allow_in_pytest=True,
        state_file=state_file,
        spawner=_fake_spawner,
    )
    assert res_cfg_off["started"] is False
    assert len(spawn_calls) == 0

    # 4. Enabled & offline & unlocked -> spawns ONCE and writes lockfile; second call within cooldown does NOT duplicate
    with mock.patch.dict("os.environ", {"ASW_LAYA_AUTOSTART": "1"}, clear=False):
        res_first = ld.ensure_daemon_running(
            url,
            state_file=state_file,
            script_path=fake_script,
            allow_in_pytest=True,
            spawner=_fake_spawner,
            cooldown_sec=30.0,
        )
        assert res_first["started"] is True
        assert res_first["pid"] == 424242
        assert state_file.is_file()
        assert len(spawn_calls) == 1

        res_second = ld.ensure_daemon_running(
            url,
            state_file=state_file,
            script_path=fake_script,
            allow_in_pytest=True,
            spawner=_fake_spawner,
            cooldown_sec=30.0,
        )
        assert res_second["started"] is False
        assert res_second["reason"] == "cooldown_active"
        assert len(spawn_calls) == 1


# --- M5: Config Defaults & Installer Deployment ---


def test_m5_config_defaults_and_installer_deployment(tmp_path: Path):
    for rel in ("core_framework/decision_config.json", ".antigravity/decision_config.json"):
        cfg = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert cfg["use_daemon"] is True
        assert cfg["auto_start_daemon"] is True
        assert cfg["server_url"] == "http://127.0.0.1:8766"
        assert cfg["daemon_timeout_sec"] == pytest.approx(1.8)

    dr = _load_decision_router("core_framework")
    assert dr.DEFAULT_DECISION_CONFIG["use_daemon"] is True
    assert dr.DEFAULT_DECISION_CONFIG["auto_start_daemon"] is True
    assert dr.DEFAULT_DECISION_CONFIG["server_url"] == "http://127.0.0.1:8766"

    install_mod = _load_module("install.py", "install_mod_laya_test")
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True)
    summary = install_mod.run_install(
        repo_root=REPO_ROOT,
        home_dir=fake_home,
        skip_rtk=True,
        skip_chub=True,
        skip_rea=True,
        skip_ast_metrics=True,
        skip_vault=True,
        skip_plugin=True,
        skip_skills=True,
    )
    assert summary["laya_daemon_installed"] is True
    assert (fake_home / ".gemini" / "scripts" / "laya_daemon.py").is_file()
    installed_cfg = json.loads((fake_home / ".gemini" / "decision_config.json").read_text(encoding="utf-8"))
    assert installed_cfg["use_daemon"] is True
    assert installed_cfg["auto_start_daemon"] is True
    assert installed_cfg["server_url"] == "http://127.0.0.1:8766"
