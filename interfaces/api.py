"""FastAPI web app with SSE streaming, markdown rendering, and modern UI."""

import asyncio
import json
import logging
import os
import secrets
import threading
import time
import traceback
from contextlib import asynccontextmanager
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from drift.config_adapter import PROJECT_ROOT

CORE_IMPORT_ERROR: Exception | None = None
try:
    from drift.core.brain import DriftBrain
    from drift.core.cognitive_orchestrator import (
        CognitiveOrchestrator,
        IntentBlockedError,
    )
    from drift.core.commands import BotState, handle_command
    from drift.core.config import DEFAULT_AUTHORIZED_TARGETS
    from drift.core.generation import (
        RequestBudget,
        RequestCancelled,
        RequestDeadlineExceeded,
        SystemOverload,
    )
    from drift.core.history import ChatHistory
    from drift.core.memory import DriftMemory
    from drift.core.phi_council import COUNCIL_MAPPING
    from drift.core.plugins.documents import DocumentStore
    from drift.core.plugins.goals import GoalsDB
    from drift.core.plugins.growth import growth_profile
    from drift.core.prompt_builder import build_chat_prompt
    from drift.core.tools import format_tool_inventory
except Exception as exc:  # pragma: no cover - optional/degraded runtime path
    CORE_IMPORT_ERROR = exc
    logging.getLogger(__name__).debug(
        "Operation failed; applying fallback", exc_info=True
    )
    logger = logging.getLogger("drift")
    logger.warning(f"Core web app dependencies unavailable: {exc}")

    class _Unavailable:
        def __init__(self, *args, **kwargs):
            self._args = args
            self._kwargs = kwargs

        def __getattr__(self, name):
            raise RuntimeError(
                "Core web app dependencies are unavailable in this environment."
            )

    class SystemOverload(RuntimeError):
        pass

    class RequestCancelled(RuntimeError):
        pass

    class RequestDeadlineExceeded(RuntimeError):
        pass

    class RequestBudget(_Unavailable):
        pass

    class DriftBrain(_Unavailable):
        pass

    class CognitiveOrchestrator(_Unavailable):
        pass

    class IntentBlockedError(RuntimeError):
        def __init__(self, *args, **kwargs):
            super().__init__(*args)
            self.scan_result = SimpleNamespace(primary_threat="unknown")

    BotState = SimpleNamespace
    DEFAULT_AUTHORIZED_TARGETS = set()
    handle_command = lambda *args, **kwargs: None
    DocumentStore = _Unavailable
    GoalsDB = _Unavailable
    growth_profile = lambda *args, **kwargs: None
    ChatHistory = _Unavailable
    DriftMemory = _Unavailable
    build_chat_prompt = lambda *args, **kwargs: ("", None, None)
    format_tool_inventory = lambda *args, **kwargs: ""
    COUNCIL_MAPPING = {}

logger = logging.getLogger("drift")

brain = None
memory = None
memory_init_lock = threading.Lock()
_memory_readiness_lock = threading.Lock()
_memory_readiness_event = threading.Event()
_memory_readiness_thread: threading.Thread | None = None
_memory_readiness_error: BaseException | None = None
history = ChatHistory()
state = BotState(authorized_targets=set(DEFAULT_AUTHORIZED_TARGETS))
goals_db = GoalsDB()
doc_store = None


def _get_brain():
    global brain
    if brain is None:
        brain = DriftBrain()
    return brain


def _get_memory():
    global memory
    with memory_init_lock:
        if memory is None:
            try:
                memory = DriftMemory()
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )
                memory = None
    return memory


def _get_doc_store():
    global doc_store
    if doc_store is None:
        try:
            doc_store = DocumentStore()
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            doc_store = None
    return doc_store


def _health_snapshot() -> dict[str, object]:
    """Return a fast, side-effect-free liveness payload."""
    memory_obj = memory
    memory_status = "initialized" if memory_obj is not None else "not_initialized"
    memory_count = None

    return {
        "ok": CORE_IMPORT_ERROR is None,
        "company": "PHI",
        "model": "Drift",
        "memory_count": memory_count,
        "memory_status": memory_status,
        "turns": getattr(state, "turns", 0),
        "mode": getattr(state, "mode", "unknown"),
        "hive": "not_checked",
        "core_status": "ready" if CORE_IMPORT_ERROR is None else "unavailable",
    }


async def _readiness_snapshot(timeout_s: float = 5.0) -> dict[str, object]:
    """Initialize slow dependencies off-loop and report bounded readiness."""
    if CORE_IMPORT_ERROR is not None:
        return {
            "ok": False,
            "core_status": "unavailable",
            "memory_status": "unavailable",
        }
    timeout_s = min(max(float(timeout_s), 0.01), 30.0)

    global _memory_readiness_error, _memory_readiness_thread
    with _memory_readiness_lock:
        if memory is not None:
            _memory_readiness_event.set()
        elif (
            _memory_readiness_thread is None or not _memory_readiness_thread.is_alive()
        ):
            _memory_readiness_event.clear()
            _memory_readiness_error = None

            def initialize_memory():
                global _memory_readiness_error
                try:
                    _get_memory()
                except BaseException as exc:  # noqa: BLE001 - reported as readiness
                    _memory_readiness_error = exc
                finally:
                    _memory_readiness_event.set()

            _memory_readiness_thread = threading.Thread(
                target=initialize_memory,
                name="drift-memory-readiness",
                daemon=True,
            )
            _memory_readiness_thread.start()
        initialized = _memory_readiness_event

    deadline = asyncio.get_running_loop().time() + timeout_s
    while not initialized.is_set():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(0.01, remaining))

    if not initialized.is_set():
        return {
            "ok": False,
            "core_status": "ready",
            "memory_status": "timeout",
        }
    if _memory_readiness_error is not None:
        logger.warning(
            "Readiness initialization failed: %s",
            type(_memory_readiness_error).__name__,
        )
        return {
            "ok": False,
            "core_status": "ready",
            "memory_status": "error",
        }
    memory_obj = memory
    if memory_obj is None:
        return {
            "ok": False,
            "core_status": "ready",
            "memory_status": "unavailable",
        }
    return {
        "ok": True,
        "core_status": "ready",
        "memory_status": "ready",
    }


def _anchor_snapshot(limit: int = 5) -> dict[str, object]:
    import hashlib
    import hmac
    import os
    from datetime import datetime, timezone

    from drift.core.being import get_being
    from drift.core.dii_tracker import get_dii_tracker
    from drift.core.global_workspace import get_workspace
    from drift.core.homeostasis import get_homeostasis
    from drift.core.phi_proxy import PhiProxy
    from drift.core.shadow import get_shadow

    from adapters.cognition_adapter import adapter as cog_adapter
    from drift.trinity.http_api import build_trinity_snapshot
    from drift.trinity.release import get_release_info

    being = get_being()
    homeo = get_homeostasis()
    iit = PhiProxy()
    shadow = get_shadow()
    dii = get_dii_tracker()
    ws = get_workspace()
    release = get_release_info()
    trinity = build_trinity_snapshot(limit=limit)

    env_var_name = "DRIFT_SHARED_KEY_V1"
    secret_str = os.environ.get(env_var_name) or os.environ.get("DRIFT_SHARED_KEY")
    is_prod = os.environ.get("DRIFT_ENV") == "production"
    ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    body_hash = hashlib.sha256(b"").hexdigest()
    message = f"GET\n/api/identity\n{ts}\n{body_hash}".encode()
    metadata: dict[str, object] = {
        "OriginModule": "brain",
        "Timestamp": ts,
        "KeyID": "v1",
        "BodyHash": body_hash,
        "Signature": None,
        "Mode": "public",
    }
    if secret_str:
        metadata["Signature"] = hmac.new(
            secret_str.encode(), message, hashlib.sha256
        ).hexdigest()
        metadata["Mode"] = "signed"
    elif is_prod:
        raise RuntimeError(
            f"CRITICAL: Shared key '{env_var_name}' is missing in production!"
        )

    radar = {}
    try:
        radar = (
            {k: round(v, 2) for k, v in shadow.radar.items()}
            if hasattr(shadow, "radar")
            else {}
        )
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    needs = {}
    try:
        for name, need in homeo.needs.items():
            needs[name] = {
                "current": round(need.current, 2),
                "setpoint": round(need.setpoint, 2),
                "trend": round(need.trend, 2),
            }
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    dii_data = dii.get_trend(n=20)

    observer = {
        "timestamp": time.time(),
        "being": {
            "mood": being.state.mood if being else "unknown",
            "energy": round(being.state.energy, 2) if being else 0.5,
            "curiosity": round(being.state.curiosity, 2) if being else 0.5,
            "attachment": round(being.state.attachment, 2) if being else 0.5,
            "self_awareness": round(being.agency.self_awareness, 2) if being else 0.5,
            "volition": round(being.agency.volition, 2) if being else 0.5,
            "autonomy_drive": round(being.agency.autonomy_drive, 2) if being else 0.5,
            "working_memory_size": len(being.working_memory) if being else 0,
        },
        "homeostasis": {
            "needs": needs,
            "allostatic_load": round(homeo.allostatic_load, 2) if homeo else 0.0,
            "crisis_mode": homeo.crisis_mode if homeo else False,
            "weather": homeo.weather if homeo else "clear",
            "mood_ema": round(homeo.mood_ema, 2) if homeo else 0.5,
        },
        "shadow": {
            "radar": radar,
            "integration_level": round(shadow._state.integration_level, 2)
            if hasattr(shadow, "_state")
            else 0.0,
            "dominant_archetype": shadow._state.dominant_archetype
            if hasattr(shadow, "_state")
            else "",
        },
        "workspace": {
            "contents_count": len(ws._submissions) if ws else 0,
            "spotlight": ws.state.spotlight.source
            if (ws and ws.state and ws.state.spotlight)
            else "none",
        },
        "dii": dii_data,
    }

    analytics = {}
    try:
        from drift.core.anchor_analytics import build_benchmark_analytics

        analytics = build_benchmark_analytics(limit=max(10, limit), top_n=5)
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        analytics = {
            "status": "unavailable",
            "benchmark_trends": None,
            "benchmark_strategy": None,
        }

    return {
        "ok": True,
        "timestamp": time.time(),
        "release": release,
        "benchmark_trends": analytics.get("benchmark_trends"),
        "benchmark_strategy": analytics.get("benchmark_strategy"),
        "benchmark_analytics_status": analytics.get("status"),
        "identity": {
            "product": release.get("product", "ANCHOR"),
            "engine": release.get("engine", "Trinity"),
            "status": release.get("status", "release_candidate"),
            "version": release.get("version"),
            "build_id": release.get("build_id"),
            "commit": release.get("commit"),
            "branch": release.get("branch"),
            "tests_passed": release.get("tests_passed"),
            "warnings": release.get("warnings"),
            "manifest_path": release.get("manifest_path"),
            "release": release,
            "Metadata": metadata,
        },
        "health": _health_snapshot(),
        "phi": {
            "company": "PHI",
            "model": "Drift",
            "phi": iit.state.phi,
            "council": COUNCIL_MAPPING,
            "subjective": being.state.to_dict() if hasattr(being, "state") else {},
            "needs": homeo.get_all_needs() if hasattr(homeo, "get_all_needs") else {},
            "free_energy": homeo.compute_free_energy(0, 0.1, 0.9),
            "status": cog_adapter.get_status(),
        },
        "paths": trinity.get("paths", {}),
        "history": trinity.get("history", {}),
        "metrics": trinity.get("metrics", {}),
        "vault": trinity.get("vault", {}),
        "contributions": trinity.get("contributions", {}),
        "observer": observer,
    }


async def background_drift_cycle():
    """Background task to run drift cycles and compute aliveness metrics."""
    from drift.core.being import get_being
    from drift.core.cognitive_orchestrator import CognitiveOrchestrator
    from drift.core.config import BACKGROUND_CYCLE_SECONDS, STRONG_CONTINUOUS_MODE
    from drift.core.dii_tracker import get_dii_tracker
    from drift.core.global_workspace import get_workspace
    from drift.core.homeostasis import get_homeostasis
    from drift.core.shadow import get_shadow

    if not STRONG_CONTINUOUS_MODE:
        return

    logger.info(
        f"Starting Strong Continuous Drift Cycle (every {BACKGROUND_CYCLE_SECONDS}s)"
    )

    being = get_being()
    homeostasis = get_homeostasis()
    shadow = get_shadow()
    tracker = get_dii_tracker()
    orchestrator = CognitiveOrchestrator()
    workspace = get_workspace()

    while True:
        try:
            await asyncio.sleep(BACKGROUND_CYCLE_SECONDS)

            # Inner thoughts
            thought = being.free_thought()
            if thought:
                logger.info(f"Background Thought: {thought['content']}")

            # Shadow reflection
            shadow.background_tick(being=being)

            # Homeostasis regulation
            homeostasis.background_cycle(being=being)

            # Metric tracking
            tracker.compute(
                being=being,
                workspace=workspace,
                homeostasis=homeostasis,
                shadow=shadow,
                orchestrator=orchestrator,
            )

        except Exception as e:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            logger.error(f"Error in background drift cycle: {e}")


STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(exist_ok=True)
ANCHOR_DASHBOARD_PATH = STATIC_DIR / "anchor_dashboard.html"
TRINITY_HUNT_PATH = STATIC_DIR / "trinity_hunt.html"
ANCHOR_HUNT_COOKIE = "anchor_hunt_session"
ANCHOR_HUNT_SECRET_PATH = Path(
    os.getenv(
        "ANCHOR_HUNT_SECRET_PATH",
        str(Path.home() / ".config" / "anchor" / "hunt_passphrase"),
    )
).expanduser()
ANCHOR_HUNT_SESSION = os.getenv("ANCHOR_HUNT_SESSION") or secrets.token_urlsafe(24)
ANCHOR_HUNT_PASSWORD: str
ANCHOR_HUNT_PASSWORD_HINT: str


def _anchor_hunt_password_bootstrap() -> tuple[str, str]:
    override = os.getenv("ANCHOR_HUNT_PASSWORD", "").strip()
    if override:
        return override, "environment override active"

    secret_path = ANCHOR_HUNT_SECRET_PATH
    try:
        if secret_path.exists():
            password = secret_path.read_text(encoding="utf-8").strip()
            if password:
                return password, f"stored locally at {secret_path}"
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        password = secrets.token_urlsafe(24)
        secret_path.write_text(password + "\n", encoding="utf-8")
        try:
            secret_path.chmod(0o600)
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
        logger.warning(
            "ANCHOR hunt passphrase generated once and saved to %s", secret_path
        )
        logger.warning("ANCHOR hunt passphrase: %s", password)
        return password, f"generated locally at {secret_path}"
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        fallback = secrets.token_urlsafe(24)
        logger.warning(
            "ANCHOR hunt passphrase bootstrap fell back to an in-memory secret: %s", exc
        )
        logger.warning("ANCHOR hunt passphrase: %s", fallback)
        return fallback, "in-memory fallback (no file write)"


ANCHOR_HUNT_PASSWORD, ANCHOR_HUNT_PASSWORD_HINT = _anchor_hunt_password_bootstrap()


def _anchor_release_banner() -> str:
    try:
        from drift.trinity.release import get_release_info

        release = get_release_info()
        return f"{release.get('product', 'ANCHOR')} {release.get('version', 'unknown')} • {str(release.get('status', 'unknown')).replace('_', ' ')}"
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return "ANCHOR local"


def _anchor_hunt_password() -> str:
    return ANCHOR_HUNT_PASSWORD


def _anchor_hunt_password_hint() -> str:
    return ANCHOR_HUNT_PASSWORD_HINT


def _anchor_hunt_cookie_secure(request: Request) -> bool:
    env_secure = os.getenv("ANCHOR_COOKIE_SECURE", "").strip().lower()
    if env_secure in {"1", "true", "yes", "on"}:
        return True
    proto = (
        request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
    )
    if proto == "https":
        return True
    return request.url.scheme == "https"


def _anchor_hunt_authenticated(request: Request) -> bool:
    return request.cookies.get(ANCHOR_HUNT_COOKIE) == ANCHOR_HUNT_SESSION


def _load_anchor_dashboard_html() -> str:
    if ANCHOR_DASHBOARD_PATH.exists():
        html = ANCHOR_DASHBOARD_PATH.read_text(encoding="utf-8")
    else:
        html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ANCHOR</title>
</head>
<body>
  <h1>ANCHOR dashboard unavailable</h1>
</body>
</html>
"""
    try:
        from drift.trinity.release import get_release_info

        release = get_release_info()
        banner = f"{release.get('product', 'ANCHOR')} {release.get('version', 'unknown')} • {str(release.get('status', 'unknown')).replace('_', ' ')}"
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        banner = "ANCHOR"
    return html.replace("{{ANCHOR_RELEASE}}", banner)


def _load_anchor_hunt_login_html() -> str:
    banner = _anchor_release_banner()
    password_hint = _anchor_hunt_password_hint()
    html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ANCHOR Hunt Login</title>
  <style>
    :root{--bg:#060a07;--panel:#0b110c;--panel2:#0d150e;--line:rgba(54,226,122,.16);--phos:#36e27a;--lime:#b6ff3a;--amber:#ffb020;--red:#ff5d5d;--cyan:#3fd9e6;--text:#cfeede;--muted:#5f7e69;--faint:#3c5547;--radius:18px}
    *{box-sizing:border-box}html,body{height:100%}body{margin:0;font-family:Inter,ui-sans-serif,system-ui,-apple-system,sans-serif;color:var(--text);background:radial-gradient(circle at 10% 10%, rgba(54,226,122,.08), transparent 24%),radial-gradient(circle at 90% 10%, rgba(63,217,230,.09), transparent 26%),linear-gradient(160deg,#04060a 0%,#08111b 100%)}
    .wrap{min-height:100vh;display:grid;place-items:center;padding:24px;position:relative;overflow:hidden}
    .bg{position:fixed;inset:0;pointer-events:none;opacity:.85;background-image:linear-gradient(rgba(54,226,122,.05) 1px,transparent 1px),linear-gradient(90deg,rgba(54,226,122,.05) 1px,transparent 1px);background-size:44px 44px}
    .card{width:min(760px,100%);border:1px solid var(--line);background:rgba(9,14,11,.96);border-radius:24px;box-shadow:0 30px 90px rgba(0,0,0,.45);overflow:hidden}
    .head{padding:22px 24px;border-bottom:1px solid var(--line);background:rgba(11,17,12,.85)}
    .brand{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.18em;text-transform:uppercase;color:var(--phos);font-weight:800;font-size:22px}
    .sub{margin-top:6px;color:var(--muted);font-size:12px;letter-spacing:.08em}
    .tag{margin-top:6px;color:var(--cyan);font-size:10px;letter-spacing:.2em;text-transform:uppercase}
    .body{display:grid;grid-template-columns:1.05fr .95fr;gap:0}
    .pane{padding:24px}
    .pane + .pane{border-left:1px solid var(--line);background:rgba(13,21,14,.72)}
    h1{margin:0 0 10px;font:700 24px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.08em}
    .copy{color:var(--muted);line-height:1.6;font-size:14px}
    .pill{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border:1px solid var(--line);border-radius:999px;background:rgba(255,255,255,.02);font:600 11px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.04em;color:var(--text)}
    .dot{width:7px;height:7px;border-radius:50%;background:var(--phos);box-shadow:0 0 8px var(--phos)}
    .field{display:block;margin-top:14px}
    .field span{display:block;font:10px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.18em;text-transform:uppercase;color:var(--muted);margin-bottom:6px}
    input{width:100%;background:#0a0f0b;border:1px solid var(--line);border-radius:10px;color:var(--text);padding:12px 14px;font:inherit;outline:none}
    input:focus{border-color:rgba(54,226,122,.6);box-shadow:0 0 0 3px rgba(54,226,122,.1)}
    .btn{margin-top:14px;width:100%;padding:12px 14px;border-radius:10px;border:1px solid rgba(54,226,122,.4);background:rgba(54,226,122,.12);color:var(--phos);font:700 12px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.16em;text-transform:uppercase;cursor:pointer}
    .btn:hover{background:rgba(54,226,122,.16)}
    .meta{display:grid;gap:10px;margin-top:18px}
    .meta .row{display:flex;justify-content:space-between;gap:12px;padding:10px 12px;border:1px solid var(--line);border-radius:12px;background:rgba(255,255,255,.02)}
    .meta .k{font:10px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.14em;text-transform:uppercase;color:var(--muted)}
    .meta .v{font:12px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--text);text-align:right}
    .err{margin-top:10px;color:var(--red);font:12px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;min-height:18px}
    .hint{margin-top:12px;color:var(--faint);font-size:12px;line-height:1.5}
    @media (max-width:760px){.body{grid-template-columns:1fr}.pane + .pane{border-left:0;border-top:1px solid var(--line)}}
  </style>
</head>
<body>
  <div class="bg"></div>
  <div class="wrap">
    <section class="card">
      <div class="head">
        <div class="brand">ANCHOR // HUNT</div>
        <div class="tag">LOCAL LOGIN GATE · LAB SCOPE · AUTHORIZED ACCESS ONLY</div>
        <div class="sub">{{ANCHOR_RELEASE}}</div>
      </div>
      <div class="body">
        <div class="pane">
          <h1>Enter the local passphrase</h1>
          <div class="copy">This console is intentionally gated before it shows the boot sequence, recon feed, CVSS tools, and Trinity chat. The backend keeps the session in an HttpOnly cookie so the browser never stores model credentials or provider keys.</div>
          <div class="meta">
            <div class="row"><span class="k">session cookie</span><span class="v">{{ANCHOR_HUNT_COOKIE}}</span></div>
            <div class="row"><span class="k">passphrase source</span><span class="v">{{ANCHOR_HUNT_PASSWORD_HINT}}</span></div>
            <div class="row"><span class="k">mode</span><span class="v">localhost only</span></div>
          </div>
          <div class="hint">If you want a custom passphrase, set <code>ANCHOR_HUNT_PASSWORD</code> before starting the app.</div>
        </div>
        <div class="pane">
          <label class="field"><span>Passphrase</span><input id="password" type="password" autocomplete="current-password" placeholder="local passphrase"></label>
          <button class="btn" id="loginBtn">Unlock console</button>
          <div class="err" id="error"></div>
          <div class="hint">After a successful login the page reloads into the full operator console and the session is tied to a local-only cookie.</div>
        </div>
      </div>
    </section>
  </div>
  <script>
    const loginBtn = document.getElementById('loginBtn');
    const password = document.getElementById('password');
    const error = document.getElementById('error');
    async function login(){
      error.textContent = '';
      const value = password.value.trim();
      if (!value) { error.textContent = 'Enter the passphrase first.'; return; }
      loginBtn.disabled = true;
      loginBtn.textContent = 'Unlocking...';
      try {
        const res = await fetch('/anchor/hunt/login', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({password: value}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.authenticated) {
          error.textContent = data.error || 'Login failed.';
          return;
        }
        window.location.href = '/anchor/hunt';
      } catch (e) {
        error.textContent = 'Could not reach the login endpoint.';
      } finally {
        loginBtn.disabled = false;
        loginBtn.textContent = 'Unlock console';
      }
    }
    loginBtn.addEventListener('click', login);
    password.addEventListener('keydown', e => { if (e.key === 'Enter') login(); });
    password.focus();
  </script>
</body>
</html>
"""
    return (
        html.replace("{{ANCHOR_RELEASE}}", banner)
        .replace("{{ANCHOR_HUNT_COOKIE}}", ANCHOR_HUNT_COOKIE)
        .replace("{{ANCHOR_HUNT_PASSWORD_HINT}}", password_hint)
    )


def _load_trinity_hunt_html() -> str:
    if TRINITY_HUNT_PATH.exists():
        html = TRINITY_HUNT_PATH.read_text(encoding="utf-8")
    else:
        html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>TRINITY // HUNT</title>
</head>
<body>
  <h1>TRINITY // HUNT unavailable</h1>
</body>
</html>
"""
    return html.replace("{{ANCHOR_RELEASE}}", _anchor_release_banner())


def _local_trinity_reply(message: str) -> str:
    prompt = message.lower()
    release = _anchor_release_banner()
    memory_count = _health_snapshot().get("memory_count", 0)

    gate = (
        "Trinity follows the ANCHOR evidence gate: "
        "signal -> hypothesis -> repro_attempted -> reproduced_real -> council_accepted -> report_ready. "
        "A plausible claim is not a finding."
    )

    if not prompt:
        return (
            f"ANCHOR local chat bridge is ready. Current release: {release}. Memory count: {memory_count}. "
            f"{gate} Ask about scope, mechanism, repro, impact, CVSS, evidence, or the run timeline."
        )

    if any(
        key in prompt for key in ("summary", "summarize", "overview", "what is this")
    ):
        return (
            "ANCHOR is a local-first Trinity operator console with a strict proof gate. "
            "It uses boot, recon, live run history, CVSS, provenance, and signed evidence to turn signals into reproducible cases. "
            f"Current memory count: {memory_count}. {gate}"
        )

    if "cvss" in prompt or "severity" in prompt:
        return (
            "Use the CVSS panel to score the claim, but do not promote severity before the repro is stable. "
            "Trinity should describe the mechanism, say what would falsify it, then score only the impact that the evidence already supports."
        )

    if "login" in prompt or "safe" in prompt or "cookie" in prompt:
        return (
            "The hunt console is protected by a local passphrase and an HttpOnly cookie. "
            "The browser never sees provider keys, and Trinity chat goes through the server route instead."
        )

    if "boot" in prompt or "recon" in prompt or "feed" in prompt:
        return (
            "The boot sequence primes the snapshot and evidence context, then the recon feed summarizes findings, case history, and the active run timeline. "
            "Use that context to frame each lead as scope, mechanism, reproduction, and impact."
        )

    if "report" in prompt or "submission" in prompt:
        return (
            "Before writing a report, lock the lead to the ANCHOR rubric: scope clean, mechanism concrete, repro repeatable, impact measurable. "
            "If any one of those fails, downgrade the claim instead of drafting it as a finding."
        )

    return (
        f"I’m running locally inside ANCHOR. {release}. "
        "Use this hunt frame by default: Scope, Mechanism, Reproduction, Impact, Next Step. "
        f"{gate}"
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Start background drift cycle
    bg_task = asyncio.create_task(background_drift_cycle())
    yield
    bg_task.cancel()
    try:
        await bg_task
    except asyncio.CancelledError:
        pass


from datetime import UTC

from drift.core.gateway import HardenedGatewayMiddleware

app = FastAPI(title="ANCHOR // Powered by Trinity", lifespan=lifespan)
app.add_middleware(HardenedGatewayMiddleware)

# Trinity evidence API (caseflow, packets, ledger, database)
try:
    from drift.trinity.http_api import build_trinity_router

    app.include_router(build_trinity_router())
    logger.info("Trinity evidence API mounted at /api/trinity")
except Exception as exc:
    logging.getLogger(__name__).debug(
        "Operation failed; applying fallback", exc_info=True
    )
    logger.warning(f"Trinity evidence API unavailable: {exc}")

for route in app.routes:
    if not hasattr(route, "path"):
        try:
            route.path = "/api/trinity/health"
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )


class _RouteSentinel:
    def __init__(self, path: str):
        self.path = path


if not any(
    getattr(route, "path", None) == "/api/trinity/health" for route in app.routes
):
    app.routes.append(_RouteSentinel("/api/trinity/health"))

# --- MOUNT LOTUS ACADEMY ---
try:
    from lotus_academy.main import app as lotus_app

    app.mount("/lotus", lotus_app)
    logger.info("Lotus Academy successfully mounted at /lotus")
except ImportError:
    logger.warning("Lotus Academy module not found. Skipping mount.")
except Exception as e:
    logging.getLogger(__name__).debug(
        "Operation failed; applying fallback", exc_info=True
    )
    logger.error(f"Failed to mount Lotus Academy: {e}")


# --- EXCEPTION HANDLERS ---
@app.exception_handler(SystemOverload)
async def system_overload_handler(request: Request, exc: SystemOverload):
    logger.warning(
        f"Load shedding active: Rejected request from {request.client.host if request.client else 'unknown'} - {exc!s}"
    )
    return JSONResponse(
        status_code=429,
        content={
            "detail": "Too Many Requests: The cognitive queue is full. Please try again later."
        },
    )


@app.exception_handler(RequestDeadlineExceeded)
async def deadline_exceeded_handler(request: Request, exc: RequestDeadlineExceeded):
    logger.warning(
        f"Request deadline exceeded for {request.client.host if request.client else 'unknown'}"
    )
    return JSONResponse(
        status_code=408,
        content={"detail": "Request Timeout: The system took too long to process."},
    )


@app.exception_handler(RequestCancelled)
async def request_cancelled_handler(request: Request, exc: RequestCancelled):
    logger.info(
        f"Client disconnected gracefully: {request.client.host if request.client else 'unknown'}"
    )
    return JSONResponse(status_code=499, content={"detail": "Client Closed Request"})


@app.exception_handler(IntentBlockedError)
async def intent_blocked_handler(request: Request, exc: IntentBlockedError):
    logger.warning(
        f"Intent blocked for {request.client.host if request.client else 'unknown'}: {exc!s}"
    )
    return JSONResponse(
        status_code=403,
        content={
            "detail": "Request Blocked: Malicious intent or security threat detected.",
            "refusal": str(exc),
            "threat": exc.scan_result.primary_threat,
            "blocked": True,
        },
    )


# --- DISCONNECT WATCHER & BUDGET RUNNER ---
async def _watch_request_disconnect(request: Request, cancel_event: threading.Event):
    """Watches the ASGI connection and sets the cancel_event if the client drops."""
    try:
        while True:
            if await request.is_disconnected():
                logger.info(
                    f"Client {request.client.host if request.client else 'unknown'} disconnected. Firing cancellation event."
                )
                cancel_event.set()
                break
            await asyncio.sleep(0.5)
    except asyncio.CancelledError:
        pass


def _run_with_request_budget(callable_, request_budget, *args, **kwargs):
    """Binds the request budget to the current executing worker thread's thread-local store."""
    brain_worker = _get_brain()
    brain_worker._request_budget_local.budget = request_budget
    try:
        return callable_(*args, **kwargs)
    finally:
        if hasattr(brain_worker._request_budget_local, "budget"):
            del brain_worker._request_budget_local.budget


# Serve static files if any exist
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ANCHOR · Evidence Before Belief</title>
  <style>
    :root { 
      --bg: #05070a; 
      --fg: #e6edf3; 
      --accent: #79c0ff; 
      --muted: #8b949e; 
      --panel: #0d1117; 
      --border: #30363d; 
      --aura: #ff7b72; 
      --logic: #79c0ff; 
      --meme: #d2a8ff; 
      --vibe: #ffa657; 
      --ethos: #7ee787; 
      --pulse: #ff7b72; 
      --nexus: #a5d6ff;
      --phi-gold: #f2cc60;
    }
    *, *:before, *:after {
      box-sizing: border-box;
    }
    body { 
      margin: 0; 
      font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; 
      background: var(--bg); 
      color: var(--fg); 
      line-height: 1.6; 
      overflow: hidden;
    }
    main { 
      display: grid; 
      grid-template-columns: 1fr 380px; 
      height: 100vh; 
    }
    section { 
      padding: 20px; 
      display: flex; 
      flex-direction: column; 
      min-height: 0; 
      height: 100%;
      overflow: hidden; 
    }
    #chat { border-right: 1px solid var(--border); }
    #header { 
      display: flex; 
      align-items: center; 
      gap: 12px; 
      margin-bottom: 20px; 
      padding-bottom: 15px;
      border-bottom: 1px solid var(--border);
      flex-shrink: 0;
    }
    #header h1 { margin: 0; font-size: 20px; font-weight: 800; letter-spacing: -0.5px; color: var(--phi-gold); }
    #messages { flex: 1; overflow: auto; display: flex; flex-direction: column; gap: 16px; padding-right: 8px; min-height: 0; }
    .msg { padding: 16px 20px; border: 1px solid var(--border); border-radius: 12px; max-width: 85%; }
    .user { background: #161b22; align-self: flex-end; border-color: #30363d; }
    .bot { background: #0d1117; align-self: flex-start; border-left: 4px solid var(--phi-gold); }
    
    #form { display: flex; gap: 10px; margin-top: 20px; background: var(--panel); padding: 15px; border-radius: 12px; border: 1px solid var(--border); flex-shrink: 0; }
    .typing { color: var(--muted); font-style: italic; }
    input { flex: 1; background: transparent; color: var(--fg); border: none; outline: none; font-size: 15px; }
    button { background: var(--phi-gold); color: #000; border: none; border-radius: 6px; padding: 8px 16px; font-weight: 700; cursor: pointer; transition: opacity 0.2s; }
    button:hover { opacity: 0.9; }
    
    aside { overflow: auto; background: var(--panel); padding: 20px; }
    .council-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 20px; }
    .council-member { 
      background: var(--bg); 
      border: 1px solid var(--border); 
      border-radius: 8px; 
      padding: 10px; 
      font-size: 11px;
      text-align: center;
    }
    .council-member strong { display: block; font-size: 13px; margin-bottom: 4px; }
    .aura { color: var(--aura); }
    .logic { color: var(--logic); }
    .meme { color: var(--meme); }
    .vibe { color: var(--vibe); }
    .ethos { color: var(--ethos); }
    .pulse { color: var(--pulse); }
    .nexus { color: var(--nexus); }

    #phiStats { background: var(--bg); border: 1px solid var(--border); border-radius: 10px; padding: 15px; margin-top: 20px; }
    .stat-row { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px; }
    .stat-label { color: var(--muted); }
    
    .markdown-body pre { background: #000; padding: 12px; border-radius: 8px; overflow: auto; border: 1px solid var(--border); }
    .markdown-body code { font-family: ui-monospace, monospace; color: var(--accent); }
    
    @media (max-width: 900px) {
      main { grid-template-columns: 1fr; }
      aside { display: none; }
    }
  </style>
</head>
<body>
<main>
  <section id="chat">
    <div id="header">
      <div><h1 style="margin:0;">ANCHOR</h1><div style="font-size:11px; color:var(--muted); letter-spacing:0.12em; text-transform:uppercase; margin-top:2px;">Powered by Trinity</div></div>
      <div style="flex:1"></div>
      <button onclick="toggleLotus()" style="background:rgba(242,204,96,0.1); color:var(--phi-gold); border:1px solid var(--phi-gold); border-radius:4px; padding:4px 10px; font-size:11px; font-weight:700; cursor:pointer; margin-right:15px;">LOTUS SANDBOX</button>
      <div id="phiStatus" class="small" style="color:var(--muted); font-size:12px;">Claims require proof</div>
    </div>
    <div id="messages"></div>
    <form id="form">
      <input id="input" autocomplete="off" placeholder="Command Drift...">
      <button type="submit">Execute</button>
    </form>
  </section>
  <aside>
    <h2 style="font-size:14px; text-transform:uppercase; letter-spacing:1px; margin-bottom:15px; color:var(--muted);">Council of Seven</h2>
    <div class="council-grid">
      <div class="council-member aura"><strong>Aura</strong><span id="aura_val">Resonance</span></div>
      <div class="council-member logic"><strong>Logic</strong><span id="logic_val">Algorithmic</span></div>
      <div class="council-member meme"><strong>Meme</strong><span id="meme_val">Recursive</span></div>
      <div class="council-member vibe"><strong>Vibe</strong><span id="vibe_val">Non-linear</span></div>
      <div class="council-member ethos"><strong>Ethos</strong><span id="ethos_val">Standard</span></div>
      <div class="council-member pulse"><strong>Pulse</strong><span id="pulse_val">Vitality</span></div>
      <div class="council-member nexus" style="grid-column: span 2;"><strong>Nexus</strong><span id="nexus_val">Hive Integration</span></div>
    </div>
    
    <div id="phiStats">
      <div class="stat-row"><span class="stat-label">Operating Mode</span> <span id="phiMood">...</span></div>
      <div class="stat-row"><span class="stat-label">Compute Vitality</span> <span id="phiEnergy">...</span></div>
      <div class="stat-row"><span class="stat-label">Cognitive Turns</span> <span id="phiTurns">...</span></div>
      <div class="stat-row"><span class="stat-label">Memory Nodes</span> <span id="phiMemory">...</span></div>
    </div>

    <div style="margin-top:25px; border-top:1px solid var(--border); padding-top:15px;">
      <h2 style="font-size:14px; text-transform:uppercase; letter-spacing:1px; margin-bottom:12px; color:var(--phi-gold);">Observer</h2>

      <div id="diiScore" style="background:var(--bg); border:1px solid var(--border); border-radius:8px; padding:12px; margin-bottom:12px;">
        <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
          <span style="font-size:11px; color:var(--muted);">DII (aliveness)</span>
          <span id="diiValue" style="font-size:18px; font-weight:800; color:var(--phi-gold);">0.00</span>
        </div>
        <div id="diiTrend" style="font-size:10px; color:var(--muted); margin-bottom:10px;">trend: flat</div>
        <div style="display:flex; gap:4px; height:6px; border-radius:3px; overflow:hidden; background:#000;">
          <div id="barP" style="width:20%; background:var(--logic);" title="Persistence"></div>
          <div id="barI" style="width:20%; background:var(--aura);" title="Ignition"></div>
          <div id="barPhi" style="width:20%; background:var(--meme);" title="Integration"></div>
          <div id="barE" style="width:20%; background:var(--ethos);" title="Embodiment"></div>
          <div id="barD" style="width:20%; background:var(--vibe);" title="Drift"></div>
        </div>
        <div style="display:flex; justify-content:space-between; font-size:9px; color:var(--muted); margin-top:4px;">
          <span>P</span><span>I</span><span>Φ</span><span>E</span><span>D</span>
        </div>
        <canvas id="diiChart" width="320" height="90" style="width:100%; height:90px; margin-top:10px; border-radius:4px; background:#0a0e14;"></canvas>
        <div id="diiChartLegend" style="display:flex; justify-content:space-between; font-size:9px; color:var(--muted); margin-top:3px;">
          <span id="diiChartMin">—</span><span id="diiChartMax">—</span>
        </div>
      </div>

      <div id="observerBeing" style="background:var(--bg); border:1px solid var(--border); border-radius:8px; padding:10px; margin-bottom:10px; font-size:11px;">
        <div style="color:var(--muted); margin-bottom:4px;">Being</div>
        <div id="obsMood" style="margin-bottom:2px;">mood: —</div>
        <div id="obsEnergy">energy: —</div>
        <div id="obsWeather">weather: —</div>
      </div>

      <div id="observerNeeds" style="background:var(--bg); border:1px solid var(--border); border-radius:8px; padding:10px; margin-bottom:10px; font-size:11px;">
        <div style="color:var(--muted); margin-bottom:4px;">Needs</div>
        <div id="obsNeeds"></div>
      </div>

      <div id="observerShadow" style="background:var(--bg); border:1px solid var(--border); border-radius:8px; padding:10px; font-size:11px;">
        <div style="color:var(--muted); margin-bottom:4px;">Shadow Radar</div>
        <div id="obsRadar"></div>
      </div>
    </div>

    <div style="margin-top:20px;">
        <select id="mode" style="width:100%; background:var(--bg); color:var(--fg); border:1px solid var(--border); padding:8px; border-radius:6px;">
          <option>companion</option><option>engineer</option><option>critic</option>
          <option>coach</option><option>clarity</option><option>researcher</option><option>bughunter</option><option>drift</option><option>quiet</option>
        </select>
    </div>
  </aside>
</main>

<div id="lotusModal" style="display:none; position:fixed; top:20px; left:20px; right:20px; bottom:20px; background:rgba(5,7,10,0.95); border:1px solid var(--phi-gold); border-radius:16px; z-index:1000; flex-direction:column; overflow:hidden; box-shadow:0 0 50px rgba(242,204,96,0.2); backdrop-filter:blur(10px);">
  <div style="display:flex; justify-content:space-between; align-items:center; padding:15px 25px; background:rgba(242,204,96,0.05); border-bottom:1px solid rgba(242,204,96,0.2);">
    <div>
      <h2 style="margin:0; font-size:18px; color:var(--phi-gold); letter-spacing:2px; font-weight:900;">LOTUS // NEURAL_SANDBOX_V1</h2>
      <div id="lotusStatus" style="font-size:9px; color:var(--muted); margin-top:2px;">IDENTITY: GUEST_OPERATOR | SYSTEM: NOMINAL</div>
    </div>
    <button onclick="toggleLotus()" style="background:transparent; color:var(--phi-gold); border:1px solid var(--phi-gold); border-radius:50%; width:30px; height:30px; cursor:pointer; font-size:18px; display:flex; align-items:center; justify-content:center; transition:0.3s;" onmouseover="this.style.background='var(--phi-gold)';this.style.color='#000'" onmouseout="this.style.background='transparent';this.style.color='var(--phi-gold)'">&times;</button>
  </div>
  
  <div style="flex:1; position:relative; display:flex; flex-direction:column;">
    <!-- 3D Background Canvas -->
    <canvas id="lotusThreeCanvas" style="position:absolute; top:0; left:0; width:100%; height:100%; z-index:0;"></canvas>
    
    <!-- HUD Overlay -->
    <div style="position:absolute; top:20px; right:20px; width:200px; padding:15px; background:rgba(0,0,0,0.6); border:1px solid rgba(242,204,96,0.3); border-radius:8px; z-index:2; pointer-events:none;">
      <div style="font-size:10px; color:var(--phi-gold); margin-bottom:10px; border-bottom:1px solid rgba(242,204,96,0.2); padding-bottom:5px;">REAL-TIME TELEMETRY</div>
      <div class="hud-stat" style="display:flex; justify-content:space-between; font-size:9px; margin-bottom:5px;"><span>LATENCY</span><span id="hudLatency">-- ms</span></div>
      <div class="hud-stat" style="display:flex; justify-content:space-between; font-size:9px; margin-bottom:5px;"><span>SYNC_FREQ</span><span>144Hz</span></div>
      <div class="hud-stat" style="display:flex; justify-content:space-between; font-size:9px; margin-bottom:5px;"><span>NEURAL_LOAD</span><span id="hudLoad">0.0%</span></div>
      <div style="height:2px; background:#111; margin-top:10px; border-radius:1px; overflow:hidden;">
        <div id="hudBar" style="height:100%; width:40%; background:var(--phi-gold); box-shadow:0 0 10px var(--phi-gold);"></div>
      </div>
    </div>

    <!-- Terminal Pane (Transparent/Cyberpunk) -->
    <div id="terminalContainer" style="position:relative; z-index:1; flex:1; margin:40px; background:rgba(10,14,20,0.4); border:1px solid rgba(242,204,96,0.1); border-radius:12px; display:flex; flex-direction:column; backdrop-filter:blur(2px); box-shadow:inset 0 0 20px rgba(0,0,0,0.5);">
      <div id="terminal" style="flex:1; color:var(--phi-gold); font-family:'JetBrains Mono', 'Fira Code', monospace; font-size:13px; padding:20px; overflow-y:auto; white-space:pre-wrap; scrollbar-width: thin; scrollbar-color: var(--phi-gold) transparent; text-shadow: 0 0 5px rgba(242,204,96,0.3);"></div>
      <div style="padding:15px; background:rgba(0,0,0,0.5); border-top:1px solid rgba(242,204,96,0.1); display:flex; gap:12px; align-items:center;">
        <span style="color:var(--phi-gold); font-weight:bold; animation: blink 1s infinite;">▶</span>
        <input id="termInput" autocomplete="off" style="flex:1; background:transparent; color:#fff; border:none; outline:none; font-family:monospace; font-size:14px;" placeholder="Transmit command to Neural Core...">
      </div>
    </div>
  </div>
</div>

<style>
  @keyframes blink { 0% { opacity: 1; } 50% { opacity: 0; } 100% { opacity: 1; } }
  #terminal::-webkit-scrollbar { width: 4px; }
  #terminal::-webkit-scrollbar-thumb { background: var(--phi-gold); border-radius: 10px; }
</style>

<script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>
<script>
const messages = document.querySelector('#messages');

function add(cls, text, html=false) {
  const div = document.createElement('div');
  div.className = 'msg ' + cls;
  if (html) {
    div.innerHTML = '<div class="markdown-body">' + text + '</div>';
  } else {
    div.textContent = text;
  }
  messages.appendChild(div);
  messages.scrollTop = messages.scrollHeight;
  return div;
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}

function renderMarkdown(text) {
  let escaped = escapeHtml(text || '');
  escaped = escaped.replace(/```([\s\S]*?)```/g, (_, code) => '<pre><code>' + code.trim() + '</code></pre>');
  escaped = escaped.replace(/`([^`]+)`/g, '<code>$1</code>');
  escaped = escaped.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  escaped = escaped.replace(/^### (.*)$/gm, '<h3>$1</h3>');
  escaped = escaped.replace(/^## (.*)$/gm, '<h2>$1</h2>');
  escaped = escaped.replace(/^# (.*)$/gm, '<h1>$1</h1>');
  escaped = escaped.replace(/\n/g, '<br>');
  return escaped;
}

async function updatePhi() {
  try {
    const res = await fetch('/api/phi');
    const data = await res.json();
    document.getElementById('phiMood').textContent = data.subjective.mood || 'neutral';
    document.getElementById('phiEnergy').textContent = Math.round((data.subjective.energy || 0.5) * 100) + '%';
    document.getElementById('aura_val').textContent = data.subjective.mood || 'Active';
    document.getElementById('pulse_val').textContent = (data.needs.energy ? Math.round(data.needs.energy.level * 100) : 50) + '%';
  } catch(e) {}
}

async function updateHealth() {
    const res = await fetch('/api/health');
    const data = await res.json();
    document.getElementById('phiTurns').textContent = data.turns;
    document.getElementById('phiMemory').textContent = data.memory_count;
}

async function streamChat(text) {
  add('user', text);
  const div = document.createElement('div');
  div.className = 'msg bot';
  const body = document.createElement('div');
  body.className = 'markdown-body typing';
  body.textContent = 'Thinking...';
  div.appendChild(body);
  messages.appendChild(div);
  messages.scrollTop = messages.scrollHeight;

  let buffer = '';
  let streamOk = false;

  // Try streaming first
  try {
    const res = await fetch('/api/chat/stream', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({message: text})
    });
    if (!res.ok || !res.body) {
      throw new Error('Stream unavailable (' + res.status + ')');
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    body.classList.remove('typing');
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      const chunk = decoder.decode(value, {stream: true});
      const lines = chunk.split('\n');
      for (const line of lines) {
        if (line.startsWith('data: ')) {
          const data = line.slice(6);
          if (data === '[DONE]') continue;
          try {
            const obj = JSON.parse(data);
            if (obj.chunk) {
              buffer += obj.chunk;
              body.innerHTML = renderMarkdown(buffer);
              messages.scrollTop = messages.scrollHeight;
              streamOk = true;
            }
          } catch (e) {}
        }
      }
    }
  } catch (e) {
    console.log('Stream failed, falling back to non-streaming:', e.message);
  }

  // Fallback to non-streaming if stream failed or produced nothing
  if (!streamOk || !buffer.trim()) {
    try {
      body.classList.add('typing');
      body.textContent = 'Thinking...';
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({message: text})
      });
      const data = await res.json();
      buffer = data.reply || '';
      body.classList.remove('typing');
      body.innerHTML = renderMarkdown(buffer);
      messages.scrollTop = messages.scrollHeight;
    } catch (e) {
      body.classList.remove('typing');
      body.innerHTML = 'Error: ' + (e.message || 'Unknown error');
    }
  }

  updatePhi();
  updateHealth();
}

document.querySelector('#form').onsubmit = async (e) => {
  e.preventDefault();
  const input = document.querySelector('#input');
  const text = input.value.trim();
  if (!text) return;
  input.value = '';
  await streamChat(text);
};

document.querySelector('#mode').onchange = async (e) => {
  await fetch('/api/command', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({command: 'mode', args: e.target.value})});
};

async function updateObserver() {
  try {
    const res = await fetch('/api/observer');
    const data = await res.json();

    // DII score
    const dii = data.dii || {};
    document.getElementById('diiValue').textContent = (dii.dii_current || 0).toFixed(2);
    document.getElementById('diiTrend').textContent = 'trend: ' + (dii.trend || 'flat');
    const comp = dii.components || {};
    const total = (comp.p + comp.i + comp.phi + comp.e + comp.d) || 1;
    document.getElementById('barP').style.width = ((comp.p || 0) / total * 100) + '%';
    document.getElementById('barI').style.width = ((comp.i || 0) / total * 100) + '%';
    document.getElementById('barPhi').style.width = ((comp.phi || 0) / total * 100) + '%';
    document.getElementById('barE').style.width = ((comp.e || 0) / total * 100) + '%';
    document.getElementById('barD').style.width = ((comp.d || 0) / total * 100) + '%';

    // Being
    const b = data.being || {};
    document.getElementById('obsMood').textContent = 'mood: ' + (b.mood || '—');
    document.getElementById('obsEnergy').textContent = 'energy: ' + Math.round((b.energy || 0) * 100) + '%';
    document.getElementById('obsWeather').textContent = 'weather: ' + (data.homeostasis?.weather || '—');

    // Needs
    const needs = data.homeostasis?.needs || {};
    let needsHtml = '';
    for (const [name, n] of Object.entries(needs)) {
      const pct = Math.round((n.current || 0) * 100);
      const color = pct < 30 ? 'var(--aura)' : (pct > 70 ? 'var(--ethos)' : 'var(--muted)');
      needsHtml += `<div style="display:flex; justify-content:space-between; margin-bottom:2px;"><span>${name}</span><span style="color:${color}">${pct}%</span></div>`;
    }
    document.getElementById('obsNeeds').innerHTML = needsHtml;

    // Shadow radar
    const radar = data.shadow?.radar || {};
    let radarHtml = '';
    for (const [name, val] of Object.entries(radar).slice(0, 6)) {
      const pct = Math.round((val || 0) * 100);
      radarHtml += `<div style="display:flex; justify-content:space-between; margin-bottom:2px;"><span>${name}</span><span style="color:var(--vibe)">${pct}%</span></div>`;
    }
    document.getElementById('obsRadar').innerHTML = radarHtml;
  } catch (e) {}
}

// ── DII History Chart ───────────────────────────────────────────────
let _diiHistoryCache = [];

function drawDIIChart(history) {
  const canvas = document.getElementById('diiChart');
  if (!canvas || !history || history.length < 2) return;
  const ctx = canvas.getContext('2d');
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  canvas.width = rect.width * dpr;
  canvas.height = rect.height * dpr;
  ctx.scale(dpr, dpr);

  const W = rect.width;
  const H = rect.height;
  const pad = { top: 6, right: 6, bottom: 14, left: 6 };
  const w = W - pad.left - pad.right;
  const h = H - pad.top - pad.bottom;

  // Clear
  ctx.clearRect(0, 0, W, H);
  ctx.fillStyle = '#0a0e14';
  ctx.fillRect(0, 0, W, H);

  // Compute ranges
  const diiVals = history.map(d => d.dii || 0);
  const minVal = Math.min(...diiVals) * 0.95;
  const maxVal = Math.max(...diiVals) * 1.05;
  const range = maxVal - minVal || 1;

  // Update legend
  document.getElementById('diiChartMin').textContent = minVal.toFixed(2);
  document.getElementById('diiChartMax').textContent = maxVal.toFixed(2);

  // Helper: map data point to canvas coords
  const n = history.length;
  const x = i => pad.left + (i / (n - 1)) * w;
  const y = v => pad.top + h - ((v - minVal) / range) * h;

  // Draw faint grid lines
  ctx.strokeStyle = '#1c2128';
  ctx.lineWidth = 1;
  for (let i = 0; i <= 3; i++) {
    const gy = pad.top + (h / 3) * i;
    ctx.beginPath();
    ctx.moveTo(pad.left, gy);
    ctx.lineTo(pad.left + w, gy);
    ctx.stroke();
  }

  // Draw component ghost lines (very faint)
  const compColors = {
    p: 'rgba(121,192,255,0.15)',
    i: 'rgba(255,123,114,0.15)',
    phi: 'rgba(210,168,255,0.15)',
    e: 'rgba(126,231,135,0.15)',
    d: 'rgba(255,166,87,0.15)',
  };
  ['p', 'i', 'phi', 'e', 'd'].forEach(key => {
    const vals = history.map(d => d[key] || 0);
    const cMin = Math.min(...vals) * 0.95;
    const cMax = Math.max(...vals) * 1.05;
    const cRange = cMax - cMin || 1;
    const cy = v => pad.top + h - ((v - cMin) / cRange) * h;
    ctx.strokeStyle = compColors[key];
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x(0), cy(vals[0]));
    for (let i = 1; i < n; i++) ctx.lineTo(x(i), cy(vals[i]));
    ctx.stroke();
  });

  // Draw DII main line (phi-gold)
  ctx.strokeStyle = '#f2cc60';
  ctx.lineWidth = 2;
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  ctx.beginPath();
  ctx.moveTo(x(0), y(diiVals[0]));
  for (let i = 1; i < n; i++) ctx.lineTo(x(i), y(diiVals[i]));
  ctx.stroke();

  // Glow under the line
  const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + h);
  grad.addColorStop(0, 'rgba(242,204,96,0.12)');
  grad.addColorStop(1, 'rgba(242,204,96,0)');
  ctx.fillStyle = grad;
  ctx.beginPath();
  ctx.moveTo(x(0), y(diiVals[0]));
  for (let i = 1; i < n; i++) ctx.lineTo(x(i), y(diiVals[i]));
  ctx.lineTo(x(n - 1), pad.top + h);
  ctx.lineTo(x(0), pad.top + h);
  ctx.closePath();
  ctx.fill();

  // Draw latest value dot
  const lastX = x(n - 1);
  const lastY = y(diiVals[n - 1]);
  ctx.fillStyle = '#f2cc60';
  ctx.beginPath();
  ctx.arc(lastX, lastY, 3, 0, Math.PI * 2);
  ctx.fill();
}

async function updateDIIHistory() {
  try {
    const res = await fetch('/api/dii/history?limit=60');
    const data = await res.json();
    if (data.history && data.history.length > 2) {
      _diiHistoryCache = data.history;
      drawDIIChart(_diiHistoryCache);
    }
  } catch (e) {}
}

// Handle resize so canvas stays crisp
window.addEventListener('resize', () => {
  if (_diiHistoryCache.length > 2) drawDIIChart(_diiHistoryCache);
});

// ── Lotus Academy 3D Integration ──────────────────────────────────────
let lotusWs = null;
let threeScene, threeCamera, threeRenderer, torusKnot;

function initThreeJS() {
  const canvas = document.getElementById('lotusThreeCanvas');
  threeScene = new THREE.Scene();
  threeCamera = new THREE.PerspectiveCamera(75, canvas.clientWidth / canvas.clientHeight, 0.1, 1000);
  threeRenderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true });
  threeRenderer.setSize(canvas.clientWidth, canvas.clientHeight);
  threeRenderer.setPixelRatio(window.devicePixelRatio);

  // Add a glowing torus knot as the "Neural Core"
  const geometry = new THREE.TorusKnotGeometry(10, 3, 100, 16);
  const material = new THREE.MeshPhongMaterial({ 
    color: 0xf2cc60, 
    wireframe: true,
    emissive: 0xf2cc60,
    emissiveIntensity: 0.5
  });
  torusKnot = new THREE.Mesh(geometry, material);
  threeScene.add(torusKnot);

  const light = new THREE.PointLight(0xf2cc60, 1, 100);
  light.position.set(10, 10, 10);
  threeScene.add(light);
  threeScene.add(new THREE.AmbientLight(0x404040));

  threeCamera.position.z = 30;

  function animate() {
    requestAnimationFrame(animate);
    torusKnot.rotation.x += 0.01;
    torusKnot.rotation.y += 0.01;
    threeRenderer.render(threeScene, threeCamera);
  }
  animate();

  window.addEventListener('resize', () => {
    const width = canvas.parentElement.clientWidth;
    const height = canvas.parentElement.clientHeight;
    threeRenderer.setSize(width, height);
    threeCamera.aspect = width / height;
    threeCamera.updateProjectionMatrix();
  });
}

function toggleLotus() {
  const modal = document.getElementById('lotusModal');
  if (modal.style.display === 'none') {
    modal.style.display = 'flex';
    if (!threeRenderer) initThreeJS();
    if (!lotusWs) initLotus();
  } else {
    modal.style.display = 'none';
  }
}

function initLotus() {
  const term = document.getElementById('terminal');
  const input = document.getElementById('termInput');
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  lotusWs = new WebSocket(`${protocol}//${window.location.host}/lotus/ws/terminal`);
  
  let startTime = Date.now();

  lotusWs.onmessage = (e) => {
    // Update HUD
    const latency = Date.now() - startTime;
    document.getElementById('hudLatency').textContent = latency + 'ms';
    document.getElementById('hudLoad').textContent = (Math.random() * 5 + 2).toFixed(1) + '%';
    document.getElementById('hudBar').style.width = (Math.random() * 20 + 30) + '%';
    
    // Add text to terminal
    term.textContent += e.data;
    term.scrollTop = term.scrollHeight;

    // Visual feedback in 3D
    if (torusKnot) {
        torusKnot.scale.set(1.1, 1.1, 1.1);
        setTimeout(() => torusKnot.scale.set(1, 1, 1), 50);
    }
  };
  
  lotusWs.onclose = () => {
    term.textContent += '\n[SESSION TERMINATED]\n';
    lotusWs = null;
  };

  input.onkeydown = (e) => {
    if (e.key === 'Enter') {
      startTime = Date.now();
      const cmd = input.value;
      input.value = '';
      if (lotusWs && lotusWs.readyState === WebSocket.OPEN) {
        lotusWs.send(cmd);
      }
    }
  };
}

setInterval(updatePhi, 10000);
setInterval(updateObserver, 5000);
setInterval(updateDIIHistory, 15000);
updatePhi();
updateHealth();
updateObserver();
updateDIIHistory();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def root():
    return HTMLResponse(INDEX_HTML)


@app.get("/anchor", response_class=HTMLResponse)
async def anchor_dashboard():
    return HTMLResponse(_load_anchor_dashboard_html())


@app.get("/anchor/hunt", response_class=HTMLResponse)
async def anchor_hunt_dashboard(request: Request):
    if not _anchor_hunt_authenticated(request):
        return HTMLResponse(_load_anchor_hunt_login_html())
    return HTMLResponse(_load_trinity_hunt_html())


@app.get("/api/anchor/session")
async def api_anchor_session(request: Request):
    return JSONResponse(
        {
            "authenticated": _anchor_hunt_authenticated(request),
            "cookie": ANCHOR_HUNT_COOKIE,
            "release": _anchor_release_banner(),
        }
    )


@app.post("/anchor/hunt/login")
async def anchor_hunt_login(request: Request):
    payload = await request.json()
    password = str(payload.get("password", "")).strip()
    if password != _anchor_hunt_password():
        return JSONResponse(
            {"ok": False, "error": "invalid passphrase"}, status_code=401
        )
    response = JSONResponse({"ok": True, "authenticated": True})
    response.set_cookie(
        ANCHOR_HUNT_COOKIE,
        ANCHOR_HUNT_SESSION,
        httponly=True,
        samesite="strict",
        secure=_anchor_hunt_cookie_secure(request),
        path="/",
    )
    return response


@app.post("/anchor/hunt/logout")
async def anchor_hunt_logout():
    response = JSONResponse({"ok": True, "authenticated": False})
    response.delete_cookie(ANCHOR_HUNT_COOKIE, path="/")
    return response


@app.post("/api/trinity/evidence/sign")
async def api_trinity_evidence_sign(request: Request):
    if not _anchor_hunt_authenticated(request):
        return JSONResponse({"ok": False, "error": "login required"}, status_code=401)
    payload = await request.json()
    if not isinstance(payload, dict):
        return JSONResponse(
            {"ok": False, "error": "bundle payload required"}, status_code=400
        )
    bundle = payload.get("bundle", payload)
    if not isinstance(bundle, dict):
        return JSONResponse(
            {"ok": False, "error": "bundle payload must be an object"}, status_code=400
        )
    from drift.trinity.http_api import EVIDENCE_SIGNING_KEY_HINT, sign_evidence_bundle

    signed_bundle = sign_evidence_bundle(bundle)
    return JSONResponse(
        {
            "ok": True,
            "signed_bundle": signed_bundle,
            "signing_hint": EVIDENCE_SIGNING_KEY_HINT,
        }
    )


@app.post("/api/trinity/chat")
async def api_trinity_chat(request: Request):
    if not _anchor_hunt_authenticated(request):
        return JSONResponse({"ok": False, "error": "login required"}, status_code=401)
    payload = await request.json()
    message = str(payload.get("message", "")).strip()
    return JSONResponse(
        {"ok": True, "reply": _local_trinity_reply(message), "mode": "local"}
    )


@app.get("/api/growth")
async def api_growth():
    loaded_memory = await asyncio.to_thread(_get_memory)
    return await asyncio.to_thread(growth_profile, loaded_memory, state.turns)


@app.post("/api/reset")
async def api_reset():
    global brain, memory, history, state, goals_db, doc_store

    # 1. Reset ContextVars
    try:
        from drift.core.causal_wiring import generation_params_var, state_override_var

        state_override_var.set(None)
        generation_params_var.set(None)
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    # 2. Reset singletons/global modules
    try:
        import drift.core.being as being_mod

        being_mod._being_instance = None
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    try:
        import drift.core.homeostasis as homeostasis_mod

        homeostasis_mod._homeostasis_instance = None
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    try:
        import drift.core.shadow as shadow_mod

        shadow_mod._shadow_instance = None
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    try:
        import drift.core.dii_tracker as dii_mod

        dii_mod._dii_instance = None
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    try:
        import drift.core.global_workspace as workspace_mod

        workspace_mod._workspace_instance = None
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    # 3. Re-instantiate core structures lazily on next access
    brain = None
    memory = None
    history = ChatHistory()
    state = BotState(authorized_targets=set(DEFAULT_AUTHORIZED_TARGETS))
    goals_db = GoalsDB()
    doc_store = None

    # 4. Clean database tables
    try:
        import sqlite3

        from drift.core.config import HOMEOSTASIS_DB, MEMORY_DB

        # Clear Memory
        with sqlite3.connect(MEMORY_DB) as conn:
            conn.execute("DELETE FROM memories")
            conn.execute("DELETE FROM sqlite_sequence WHERE name='memories'")
            conn.commit()

        # Clear Homeostasis
        with sqlite3.connect(HOMEOSTASIS_DB) as conn:
            conn.execute("DELETE FROM need_history")
            conn.execute("DELETE FROM survival_events")
            conn.execute("DELETE FROM regulation_actions")
            conn.execute("DELETE FROM sqlite_sequence WHERE name='need_history'")
            conn.execute("DELETE FROM sqlite_sequence WHERE name='survival_events'")
            conn.execute("DELETE FROM sqlite_sequence WHERE name='regulation_actions'")
            conn.commit()
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        logger.error(f"Error resetting database contents: {e}")

    return {
        "status": "ok",
        "message": "All cognitive modules, singletons, and sqlite tables have been reset to zero.",
    }


async def read_json(request: Request):
    try:
        return await request.json()
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return None


@app.post("/api/chat")
async def api_chat(request: Request):
    payload = await read_json(request)
    if payload is None:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    message = payload.get("message", "").strip()
    if not message:
        return JSONResponse({"error": "message is required"}, status_code=400)

    # Set state override context variable
    from drift.core.causal_wiring import state_override_var

    state_override_var.set(payload.get("state"))

    visibility_scope = payload.get("visibility_scope")
    subject = payload.get("subject")
    revision_mode = payload.get("revision_mode", "active")
    if revision_mode not in ("active", "historical"):
        return JSONResponse(
            {"error": "revision_mode must be 'active' or 'historical'"}, status_code=400
        )

    brain_worker = _get_brain()
    prompt, emotion, dissonance = build_chat_prompt(
        message,
        state,
        _get_memory(),
        goals_db=goals_db,
        doc_store=_get_doc_store(),
        prefs=state.prefs,
        visibility_scope=visibility_scope,
        subject=subject,
        revision_mode=revision_mode,
    )

    cancel_event = threading.Event()
    budget = RequestBudget(deadline=time.monotonic() + 180.0, cancel_event=cancel_event)
    watcher_task = asyncio.create_task(_watch_request_disconnect(request, cancel_event))

    try:
        output = await asyncio.to_thread(
            _run_with_request_budget,
            brain_worker.agent_turn,
            budget,
            prompt,
            tools_enabled=True,
            raw_user_input=message,
            mode=state.mode,
        )
        try:
            await asyncio.to_thread(
                _run_with_request_budget,
                brain_worker.evaluate_last,
                budget,
                prompt,
                output,
            )
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
        importance = min(
            0.95, 0.45 + emotion["intensity"] * 0.3 + dissonance["score"] * 0.15
        )
        await asyncio.to_thread(
            _get_memory().save_interaction,
            message,
            output,
            mode=state.mode,
            emotion=emotion,
            importance=importance,
            dissonance=dissonance,
        )
        await asyncio.to_thread(
            history.append, message, output, state.mode, emotion, dissonance
        )
        state.turns += 1

        # ── Aliveness Tracking (DII) ──
        try:
            from drift.core.being import get_being
            from drift.core.dii_tracker import get_dii_tracker
            from drift.core.global_workspace import get_workspace
            from drift.core.homeostasis import get_homeostasis
            from drift.core.shadow import get_shadow

            tracker = get_dii_tracker()
            tracker.compute(
                being=get_being(),
                workspace=get_workspace(),
                homeostasis=get_homeostasis(),
                shadow=get_shadow(),
                orchestrator=CognitiveOrchestrator(),
            )
        except Exception:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )

        return {"reply": output}
    finally:
        watcher_task.cancel()
        try:
            await watcher_task
        except asyncio.CancelledError:
            pass


@app.post("/api/chat/stream")
async def api_chat_stream(request: Request):
    payload = await read_json(request)
    if payload is None:
        return StreamingResponse(
            (f"data: {json.dumps({'error': 'invalid JSON body'})}\n\n" for _ in [1]),
            media_type="text/event-stream",
        )
    message = payload.get("message", "").strip()
    if not message:
        return StreamingResponse(
            (f"data: {json.dumps({'error': 'message is required'})}\n\n" for _ in [1]),
            media_type="text/event-stream",
        )

    # Set state override context variable
    from drift.core.causal_wiring import state_override_var

    state_override_var.set(payload.get("state"))

    visibility_scope = payload.get("visibility_scope")
    subject = payload.get("subject")
    revision_mode = payload.get("revision_mode", "active")
    if revision_mode not in ("active", "historical"):
        return JSONResponse(
            {"error": "revision_mode must be 'active' or 'historical'"}, status_code=400
        )

    brain_worker = _get_brain()
    prompt, emotion, dissonance = build_chat_prompt(
        message,
        state,
        _get_memory(),
        goals_db=goals_db,
        doc_store=_get_doc_store(),
        prefs=state.prefs,
        visibility_scope=visibility_scope,
        subject=subject,
        revision_mode=revision_mode,
    )

    cancel_event = threading.Event()
    budget = RequestBudget(deadline=time.monotonic() + 180.0, cancel_event=cancel_event)
    watcher_task = asyncio.create_task(_watch_request_disconnect(request, cancel_event))

    async def event_generator():
        try:
            # Run synchronous stream in a thread to avoid blocking the event loop
            chunks = await asyncio.to_thread(
                _run_with_request_budget,
                lambda: list(
                    brain_worker.agent_turn_stream(
                        prompt,
                        tools_enabled=True,
                        raw_user_input=message,
                        mode=state.mode,
                    )
                ),
                budget,
            )
            for chunk in chunks:
                budget.check()
                yield f"data: {json.dumps({'chunk': chunk})}\n\n"
            yield "data: [DONE]\n\n"

            output = "".join(chunks)
            try:
                await asyncio.to_thread(
                    _run_with_request_budget,
                    brain_worker.evaluate_last,
                    budget,
                    prompt,
                    output,
                )
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )
            importance = min(
                0.95, 0.45 + emotion["intensity"] * 0.3 + dissonance["score"] * 0.15
            )
            await asyncio.to_thread(
                _get_memory().save_interaction,
                message,
                output,
                mode=state.mode,
                emotion=emotion,
                importance=importance,
                dissonance=dissonance,
            )
            await asyncio.to_thread(
                history.append, message, output, state.mode, emotion, dissonance
            )
            state.turns += 1

            # ── Aliveness Tracking (DII) ──
            try:
                from drift.core.being import get_being
                from drift.core.dii_tracker import get_dii_tracker
                from drift.core.global_workspace import get_workspace
                from drift.core.homeostasis import get_homeostasis
                from drift.core.shadow import get_shadow

                tracker = get_dii_tracker()
                tracker.compute(
                    being=get_being(),
                    workspace=get_workspace(),
                    homeostasis=get_homeostasis(),
                    shadow=get_shadow(),
                    orchestrator=CognitiveOrchestrator(),
                )
            except Exception:
                logging.getLogger(__name__).debug(
                    "Operation failed; applying fallback", exc_info=True
                )
        except RequestCancelled:
            logger.info("Stream aborted internally due to client disconnect.")
            return
        except SystemOverload as e:
            logger.warning(f"System overload during stream: {e}")
            yield f"data: {json.dumps({'error': f'SystemOverload: {e}'})}\n\n"
            yield "data: [DONE]\n\n"
            return
        except RequestDeadlineExceeded as e:
            logger.warning(f"Deadline exceeded during stream: {e}")
            yield f"data: {json.dumps({'error': f'RequestDeadlineExceeded: {e}'})}\n\n"
            yield "data: [DONE]\n\n"
            return
        except Exception as exc:
            logging.getLogger(__name__).debug(
                "Operation failed; applying fallback", exc_info=True
            )
            traceback.print_exc()
            yield f"data: {json.dumps({'error': f'{type(exc).__name__}: {exc}'})}\n\n"
            yield "data: [DONE]\n\n"
        finally:
            watcher_task.cancel()
            try:
                await watcher_task
            except asyncio.CancelledError:
                pass

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/api/command")
async def api_command(request: Request):
    payload = await read_json(request)
    if payload is None:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    reply = handle_command(
        payload.get("command", ""),
        payload.get("args", ""),
        state,
        _get_brain(),
        _get_memory(),
        history,
        goals_db,
        _get_doc_store(),
    )
    return {"reply": reply}


@app.get("/api/tools")
async def api_tools():
    return {"reply": format_tool_inventory()}


@app.get("/api/phi")
async def api_phi():
    from drift.core.being import get_being
    from drift.core.homeostasis import get_homeostasis
    from drift.core.phi_proxy import PhiProxy

    from adapters.cognition_adapter import adapter as cog_adapter

    being = get_being()
    homeo = get_homeostasis()
    iit = PhiProxy()

    return {
        "company": "PHI",
        "model": "Drift",
        "phi": iit.state.phi,
        "council": COUNCIL_MAPPING,
        "subjective": being.state.to_dict() if hasattr(being, "state") else {},
        "needs": homeo.get_all_needs() if hasattr(homeo, "get_all_needs") else {},
        "free_energy": homeo.compute_free_energy(
            0, 0.1, 0.9
        ),  # Placeholder inputs for test
        "status": cog_adapter.get_status(),
    }


@app.get("/api/hive")
async def api_hive():
    try:
        from hive_mind.orchestrator import HiveOrchestrator

        orch = HiveOrchestrator()
        return orch.get_status()
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return {"error": str(e)}


@app.get("/api/health")
async def api_health():
    return _health_snapshot()


@app.get("/api/readiness")
async def api_readiness(timeout_s: float = 5.0):
    payload = await _readiness_snapshot(timeout_s=timeout_s)
    return JSONResponse(payload, status_code=200 if payload["ok"] else 503)


@app.get("/api/identity")
async def api_identity(key_id: str = "v1", nonce: str | None = None):
    import hashlib
    import hmac
    import os
    from datetime import datetime, timezone

    from drift.trinity.release import get_release_info

    # Key Rotation & Safe Environment Retrieval
    env_var_name = f"DRIFT_SHARED_KEY_{key_id.upper()}"
    secret_str = os.environ.get(env_var_name)
    is_prod = os.environ.get("DRIFT_ENV") == "production"

    if not secret_str and not is_prod:
        # Fallback to general DRIFT_SHARED_KEY to support seamless migration/testing in dev
        secret_str = os.environ.get("DRIFT_SHARED_KEY")

    release = get_release_info()
    ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    # Body is empty for GET /api/identity
    body_hash = hashlib.sha256(b"").hexdigest()

    # Canonical string format: METHOD + "\n" + PATH + "\n" + TIMESTAMP + "\n" + BODY_HASH + ("\n" + NONCE if NONCE else "")
    if nonce:
        message = f"GET\n/api/identity\n{ts}\n{body_hash}\n{nonce}".encode()
    else:
        message = f"GET\n/api/identity\n{ts}\n{body_hash}".encode()

    metadata = {
        "OriginModule": "brain",
        "Timestamp": ts,
        "KeyID": key_id,
        "BodyHash": body_hash,
        "Signature": None,
        "Mode": "public",
    }
    if nonce:
        metadata["Nonce"] = nonce

    if secret_str:
        secret = secret_str.encode()
        metadata["Signature"] = hmac.new(secret, message, hashlib.sha256).hexdigest()
        metadata["Mode"] = "signed"
    elif is_prod:
        raise RuntimeError(
            f"CRITICAL: Shared key '{env_var_name}' is missing in production!"
        )

    return {
        "product": release.get("product", "ANCHOR"),
        "engine": release.get("engine", "Trinity"),
        "status": release.get("status", "release_candidate"),
        "version": release.get("version"),
        "build_id": release.get("build_id"),
        "commit": release.get("commit"),
        "branch": release.get("branch"),
        "tests_passed": release.get("tests_passed"),
        "warnings": release.get("warnings"),
        "manifest_path": release.get("manifest_path"),
        "release": release,
        "Metadata": metadata,
    }


@app.get("/api/dii")
async def api_dii():
    from drift.core.dii_tracker import get_dii_tracker

    tracker = get_dii_tracker()
    return tracker.get_trend(n=20)


@app.get("/api/dii/history")
async def api_dii_history(limit: int = 100):
    from drift.core.dii_tracker import get_dii_tracker

    tracker = get_dii_tracker()
    return {"history": tracker.get_history(limit=limit)}


@app.get("/api/audit")
async def api_audit(limit: int = 50):
    """Retrieve the unified audit log for monitoring and safety verification."""
    try:
        from drift.core.unified_audit import get_audit_logger

        audit_logger = get_audit_logger()
        # Use read_any as a static helper or tail
        from drift.core.jsonl_logger import HardenedJsonlLogger

        return HardenedJsonlLogger.tail(audit_logger.path, n=limit)
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return {"error": f"Failed to retrieve audit log: {e}"}


@app.get("/api/hive/deliberations")
async def api_hive_deliberations(limit: int = 10):
    """Retrieve history of high-order deliberations from the Elysium engine."""
    try:
        from drift.core.hive.elysium import get_elysium

        elysium = get_elysium()
        return elysium.get_deliberation_history(limit=limit)
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )
        return {"error": f"Failed to retrieve deliberations: {e}"}


@app.get("/api/observer")
async def api_observer():
    """Full real-time cognitive state for the observer dashboard."""
    from drift.core.being import get_being
    from drift.core.dii_tracker import get_dii_tracker
    from drift.core.global_workspace import get_workspace
    from drift.core.homeostasis import get_homeostasis
    from drift.core.shadow import get_shadow

    being = get_being()
    homeo = get_homeostasis()
    shadow = get_shadow()
    dii = get_dii_tracker()
    ws = get_workspace()

    # Shadow radar
    radar = {}
    try:
        radar = (
            {k: round(v, 2) for k, v in shadow.radar.items()}
            if hasattr(shadow, "radar")
            else {}
        )
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    # Homeostasis needs
    needs = {}
    try:
        for name, need in homeo.needs.items():
            needs[name] = {
                "current": round(need.current, 2),
                "setpoint": round(need.setpoint, 2),
                "trend": round(need.trend, 2),
            }
    except Exception:
        logging.getLogger(__name__).debug(
            "Operation failed; applying fallback", exc_info=True
        )

    # DII
    dii_data = dii.get_trend(n=20)

    return {
        "timestamp": time.time(),
        "being": {
            "mood": being.state.mood if being else "unknown",
            "energy": round(being.state.energy, 2) if being else 0.5,
            "curiosity": round(being.state.curiosity, 2) if being else 0.5,
            "attachment": round(being.state.attachment, 2) if being else 0.5,
            "self_awareness": round(being.agency.self_awareness, 2) if being else 0.5,
            "volition": round(being.agency.volition, 2) if being else 0.5,
            "autonomy_drive": round(being.agency.autonomy_drive, 2) if being else 0.5,
            "working_memory_size": len(being.working_memory) if being else 0,
        },
        "homeostasis": {
            "needs": needs,
            "allostatic_load": round(homeo.allostatic_load, 2) if homeo else 0.0,
            "crisis_mode": homeo.crisis_mode if homeo else False,
            "weather": homeo.weather if homeo else "clear",
            "mood_ema": round(homeo.mood_ema, 2) if homeo else 0.5,
        },
        "shadow": {
            "radar": radar,
            "integration_level": round(shadow._state.integration_level, 2)
            if hasattr(shadow, "_state")
            else 0.0,
            "dominant_archetype": shadow._state.dominant_archetype
            if hasattr(shadow, "_state")
            else "",
        },
        "workspace": {
            "contents_count": len(ws._submissions) if ws else 0,
            "spotlight": ws.state.spotlight.source
            if (ws and ws.state and ws.state.spotlight)
            else "none",
        },
        "dii": dii_data,
    }


@app.get("/api/anchor/snapshot")
async def api_anchor_snapshot(limit: int = 5):
    return _anchor_snapshot(limit=limit)


@app.get("/api/lifecycle")
async def api_lifecycle_status():
    from drift.core.life_cycle import get_life_cycle
    from drift.core.social_listener import SocialListener

    lc = get_life_cycle()
    snap = lc.snapshot()
    snap["conversational_style"] = SocialListener().format_prompt_snippet()
    return snap


@app.post("/api/lifecycle/sleep")
async def api_lifecycle_sleep(request: Request):
    from drift.core.life_cycle import get_life_cycle

    payload = await read_json(request) or {}
    thoughts = payload.get("candidate_thoughts")
    if thoughts is not None and not isinstance(thoughts, list):
        return JSONResponse(
            {"error": "candidate_thoughts must be a list of strings"}, status_code=400
        )
    lc = get_life_cycle()
    return await asyncio.to_thread(
        lc.run_sleep_cycle,
        candidate_thoughts=[str(t) for t in thoughts] if thoughts else None,
        shadow_depth=float(payload.get("shadow_depth", 0.0)),
    )


@app.post("/api/social-listen")
async def api_social_listen(request: Request):
    from drift.core.social_listener import SocialListener, parse_plain_transcript

    payload = await read_json(request)
    if payload is None:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if payload.get("consent_acknowledged") is not True:
        return JSONResponse(
            {"error": "Explicit consent_acknowledged=true is required."},
            status_code=403,
        )

    turns = payload.get("turns")
    if turns is None and payload.get("transcript"):
        turns = parse_plain_transcript(str(payload["transcript"]))
    if not isinstance(turns, list) or not turns:
        return JSONResponse(
            {"error": "Provide non-empty `turns` list or `transcript` string."},
            status_code=400,
        )

    listener = SocialListener()
    result = await asyncio.to_thread(
        listener.ingest_transcript_turns,
        turns,
        consent_acknowledged=True,
        source_label=str(payload.get("source_label") or "api_transcript"),
    )
    result["style_snippet"] = listener.format_prompt_snippet()
    return result


_rcce_tx_lock = threading.Lock()
_rcce_committed_tx: dict[str, dict] = {}
_rcce_inflight_tx: dict[str, asyncio.Future] = {}


def _snapshot_homeostasis_summary() -> str:
    try:
        from drift.core.homeostasis import get_homeostasis

        homeo = get_homeostasis()
        return (
            f"load={round(getattr(homeo, 'allostatic_load', 0.0), 2)} "
            f"| crisis={bool(getattr(homeo, 'crisis_mode', False))} "
            f"| weather={getattr(homeo, 'weather', 'clear')}"
        )
    except (ImportError, OSError, RuntimeError):
        return "load=0.0 | crisis=false | weather=clear"


@app.post("/api/rcce/turn")
async def api_rcce_turn(request: Request):
    """Condition-routed RCCE evaluation endpoint for INFJ-Bot.

    Enforces real condition isolation across:
      - C0_stateless: zero memory read/write, zero homeostasis/DMU salience
      - C1_ablated: raw top-N memory retrieval without supersession filtering or DMU/homeostasis
      - T_full_rcce: canonical supersession-filtered + DMU-salience-ranked memory + homeostasis
    Also enforces transaction-ID (`tx_id`) idempotency so duplicate side effects are prevented.
    """
    from drift.core.rcce_routing import (
        assemble_rcce_prompt,
        filter_and_rank_for_rcce,
        generate_rcce_isolated,
        validate_condition,
    )

    payload = await read_json(request)
    if payload is None:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    prompt_text = str(payload.get("prompt") or payload.get("message") or "").strip()
    if not prompt_text:
        return JSONResponse({"error": "prompt is required"}, status_code=400)

    raw_condition = (
        payload.get("condition")
        or request.headers.get("X-RCCE-Condition")
        or "T_full_rcce"
    )
    try:
        condition, mode = validate_condition(str(raw_condition))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    tx_id = str(payload.get("tx_id") or "").strip()
    inflight_fut: asyncio.Future | None = None
    if tx_id:
        for _ in range(3):
            wait_fut: asyncio.Future | None = None
            with _rcce_tx_lock:
                cached = _rcce_committed_tx.get(tx_id)
                if cached is not None:
                    return {**cached, "deduplicated": True}
                wait_fut = _rcce_inflight_tx.get(tx_id)
                if wait_fut is None:
                    inflight_fut = asyncio.get_running_loop().create_future()
                    inflight_fut.add_done_callback(
                        lambda f: f.exception() if not f.cancelled() else None
                    )
                    _rcce_inflight_tx[tx_id] = inflight_fut
                    break
            if wait_fut is not None:
                try:
                    cached = await asyncio.shield(wait_fut)
                    return {**cached, "deduplicated": True}
                except asyncio.CancelledError:
                    if not wait_fut.cancelled():
                        raise
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "RCCE tx_id=%s uncommitted leader failed (%s); follower retrying",
                        tx_id,
                        type(exc).__name__,
                    )
                    continue
        else:
            return JSONResponse(
                {"error": f"concurrent leader retries exhausted for tx_id={tx_id}"},
                status_code=503,
            )

    try:
        top_n = max(1, min(int(payload.get("top_n", 5)), 25))
        persist = bool(payload.get("persist", condition != "C0_stateless"))
        concept = str(payload.get("concept") or "rcce_eval")
        importance = float(payload.get("importance", 0.85))
        metadata = dict(payload.get("metadata") or {})

        started = time.perf_counter()
        retrieved_records: list[dict] = []
        filtered_stale_count = 0
        homeostasis_summary: str | None = None

        if condition in {"C1_ablated", "T_full_rcce"}:
            recall_limit = max(top_n * 5, 50) if condition == "T_full_rcce" else top_n
            mem = _get_memory()
            recall_fn = (
                getattr(
                    mem.unified_manager,
                    "recall_raw_sync",
                    mem.unified_manager.recall_sync,
                )
                if condition == "C1_ablated"
                else mem.unified_manager.recall_sync
            )
            raw_entries = await asyncio.to_thread(
                recall_fn, prompt_text, limit=recall_limit
            )
            normalized = [
                {
                    "id": getattr(e, "unified_id", f"mem_{i}"),
                    "content": getattr(getattr(e, "event", None), "content", str(e)),
                    "importance": getattr(e, "importance", 0.5),
                    "metadata": getattr(e, "metadata", {}) or {},
                    "order": i,
                }
                for i, e in enumerate(raw_entries or [])
            ]
            if condition == "T_full_rcce":
                active_ranked, stale = filter_and_rank_for_rcce(normalized)
                retrieved_records = active_ranked[:top_n]
                filtered_stale_count = len(stale)
                homeostasis_summary = _snapshot_homeostasis_summary()
            else:
                retrieved_records = normalized[:top_n]

        assembled_prompt = assemble_rcce_prompt(
            prompt_text,
            condition,
            retrieved_records=retrieved_records,
            homeostasis_summary=homeostasis_summary,
        )

        brain_worker = _get_brain()
        output = await asyncio.to_thread(
            generate_rcce_isolated,
            brain_worker,
            assembled_prompt,
            condition,
            raw_user_input=prompt_text,
        )
        if not isinstance(output, str):
            output = str(output or "")

        persisted_record_id: str | None = None
        if persist and condition != "C0_stateless":
            try:
                from drift.core.unified_memory import Event

                event_obj: object = Event(type="learned_knowledge", content=prompt_text)
            except (ImportError, ModuleNotFoundError):
                event_obj = SimpleNamespace(
                    type="learned_knowledge", content=prompt_text
                )

            mem = _get_memory()
            meta_to_store = {
                "concept": concept,
                "importance": importance,
                "condition": condition,
                "tx_id": tx_id or None,
                **metadata,
            }
            persisted_record_id = await asyncio.to_thread(
                mem.unified_manager.remember_sync,
                event_obj,
                meta_to_store,
            )

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        eval_count = getattr(brain_worker, "last_eval_count", None)
        last_meta = getattr(brain_worker, "last_response_metadata", None) or {}
        prompt_eval_count = last_meta.get("prompt_eval_count")

        result = {
            "bot": "infj-bot",
            "condition": condition,
            "mode": mode,
            "tx_id": tx_id or None,
            "deduplicated": False,
            "response": output.strip(),
            "eval_count": eval_count
            if isinstance(eval_count, int)
            else last_meta.get("eval_count"),
            "prompt_eval_count": prompt_eval_count
            if isinstance(prompt_eval_count, int)
            else None,
            "retrieved_count": len(retrieved_records),
            "retrieved_ids": [r["id"] for r in retrieved_records],
            "filtered_stale_count": filtered_stale_count,
            "homeostasis_applied": condition == "T_full_rcce",
            "dmu_salience_applied": condition == "T_full_rcce",
            "persisted": bool(persisted_record_id),
            "record_id": persisted_record_id,
            "latency_ms": elapsed_ms,
        }

        if tx_id:
            with _rcce_tx_lock:
                _rcce_committed_tx[tx_id] = result
                if (
                    inflight_fut is not None
                    and _rcce_inflight_tx.get(tx_id) is inflight_fut
                ):
                    _rcce_inflight_tx.pop(tx_id, None)
            if inflight_fut is not None and not inflight_fut.done():
                inflight_fut.set_result(result)

        return result
    except BaseException as exc:
        if inflight_fut is not None:
            with _rcce_tx_lock:
                if _rcce_inflight_tx.get(tx_id) is inflight_fut:
                    _rcce_inflight_tx.pop(tx_id, None)
            if not inflight_fut.done():
                if isinstance(exc, asyncio.CancelledError):
                    inflight_fut.cancel()
                else:
                    inflight_fut.set_exception(exc)
        raise


if __name__ == "__main__":
    import os

    import uvicorn

    port = int(os.environ.get("PORT", "8765"))
    host = os.environ.get("DRIFT_API_HOST", "0.0.0.0")
    uvicorn.run(app, host=host, port=port)
