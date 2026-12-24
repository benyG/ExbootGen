import os
import re
import random
import json
import time
import threading
import uuid
import hashlib
import hmac
from collections import deque
from urllib.parse import quote, urlparse
from textwrap import dedent
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Dict, Iterable, List, Optional, Tuple
from datetime import datetime, date, time as dt_time, timedelta
from calendar import monthrange

try:  # pragma: no cover - optional runtime dependency
    from celery import Celery  # type: ignore
    from celery.exceptions import CeleryError  # type: ignore
    from celery.schedules import crontab  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - fallback for environments without Celery
    class CeleryError(Exception):
        """Fallback CeleryError used when the dependency is unavailable."""

    class _CeleryConfig(SimpleNamespace):
        def update(self, *_, **kwargs):
            self.__dict__.update(kwargs)

    class Celery:  # type: ignore
        def __init__(self, *_, **__):
            # Run tasks eagerly by default when Celery isn't installed so that
            # development environments without the dependency can still execute
            # long running jobs synchronously instead of crashing at runtime.
            self.conf = _CeleryConfig(task_always_eager=True, task_eager_propagates=True)

        def task(self, bind: bool = False, name: str | None = None):
            def decorator(func):
                def apply_async(*, args=None, kwargs=None, task_id=None):
                    if not getattr(self.conf, "task_always_eager", False):
                        raise CeleryError(
                            "Celery n'est pas installé. Veuillez ajouter la dépendance 'celery' pour l'exécution asynchrone."
                        )
                    args = args or ()
                    kwargs = kwargs or {}
                    if bind:
                        request_id = task_id or uuid.uuid4().hex
                        bound_self = SimpleNamespace(request=SimpleNamespace(id=request_id))
                        func(bound_self, *args, **kwargs)
                        return SimpleNamespace(id=request_id, get=lambda: None)
                    func(*args, **kwargs)
                    return SimpleNamespace(id=task_id, get=lambda: None)

                func.apply_async = lambda *, args=None, kwargs=None, task_id=None: apply_async(
                    args=args, kwargs=kwargs, task_id=task_id
                )
                return func

            return decorator

        def conf_update(self, **kwargs):
            self.conf.update(**kwargs)

    def crontab(*_, **__):  # type: ignore
        return 60


from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, session, url_for

try:  # pragma: no cover - optional runtime dependency
    from kombu.exceptions import OperationalError  # type: ignore
except (ModuleNotFoundError, ImportError):  # pragma: no cover - fallback when kombu is absent
    class OperationalError(Exception):
        """Fallback OperationalError used when kombu is unavailable."""

try:  # pragma: no cover - optional runtime dependency
    from redis.exceptions import RedisError  # type: ignore
except (ModuleNotFoundError, ImportError):  # pragma: no cover - fallback when redis is absent
    class RedisError(Exception):
        """Fallback RedisError used when the redis dependency is unavailable."""

from config import (
    API_REQUEST_DELAY,
    CONSOLE_BASE_URL,
    DISTRIBUTION,
    EXAMBOOT_BASE_URL,
    GUI_PASSWORD,
    MONTHLY_REVENUE_GOAL,
    SESSION_INACTIVITY_MINUTES,
    VIDEO_AUTO_CHANNELS,
    VIDEO_MAX_ATTEMPTS,
    _distribution_total,
)
import db
from eraser_api import render_diagram
from jobs import (
    JobContext,
    JobStoreError,
    cache_job_snapshot,
    create_job_store,
    get_cached_status,
    initialise_job,
    mark_job_paused,
    mark_job_resumed,
    set_cached_status,
)
from openai_api import (
    analyze_certif,
    correct_questions,
    detect_invalid_questions,
    extract_answers_from_image,
    generate_code_cert_keys,
    generate_questions,
)

from dom import dom_bp
from module_blueprints import module_blueprints_bp
from move import move_bp
from reloc import reloc_bp
from pdf_importer import pdf_bp
from question_checks import AnswerTooLongError
from quest import quest_bp
from edit_questions import edit_question_bp
from articles import (
    articles_bp,
    render_x_callback,
    run_scheduled_carousel_publication,
    run_scheduled_publication,
    SocialPostResult,
    _fetch_carousel_topics,
    ensure_exam_url,
    ExambootTestGenerationError,
)
from handsonlab import hol_bp
from notifications import build_failure_notice, notify_admin
from outreach import build_messages, gift_link, next_follow_up
from quizvideo import QuizVideoError, build_caption, build_quiz_video, video_link
import videopub

# Instanciation de l'application Flask
BASE_DIR = Path(__file__).resolve().parent
app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
)
# Minimal secret key required for session-based authentication protecting the UI
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "exboot-secret-key")
# Enforce a maximum duration of inactivity before sessions expire.
app.permanent_session_lifetime = timedelta(minutes=SESSION_INACTIVITY_MINUTES)

WEBHOOK_EVENT_LIMIT = 200
WEBHOOK_EVENTS: deque[Dict[str, object]] = deque(maxlen=WEBHOOK_EVENT_LIMIT)
WEBHOOK_EVENT_LOCK = Lock()
WEBHOOK_EVENT_COUNTER = 0
WEBHOOK_REDIS_KEY = os.getenv("WEBHOOK_REDIS_KEY", "exboot:webhook_events")
WEBHOOK_REDIS_CLIENT = None


def _ensure_login_template() -> None:
    """Guarantee that a login template exists even in truncated deployments."""

    templates_dir = BASE_DIR / "templates"
    templates_dir.mkdir(parents=True, exist_ok=True)
    login_template = templates_dir / "login.html"
    if login_template.exists():
        return

    login_template.write_text(
        dedent(
            """\
            <!DOCTYPE html>
            <html lang="fr">
            <head>
              <meta charset="UTF-8">
              <meta name="viewport" content="width=device-width, initial-scale=1.0">
              <title>Connexion · ExbootGen</title>
            </head>
            <body>
              <h1>Connexion</h1>
              <p>Page de connexion générée automatiquement : ajoutez le fichier templates/login.html pour personnaliser l'interface.</p>
              <form method="post">
                <label>Nom d'utilisateur <input name="username" type="text" required></label><br>
                <label>Mot de passe <input name="password" type="password" required></label><br>
                <button type="submit">Se connecter</button>
                {% if error %}
                  <div style="color: red;">{{ error }}</div>
                {% endif %}
              </form>
            </body>
            </html>
            """
        ),
        encoding="utf-8",
    )
    app.logger.warning(
        "Le fichier templates/login.html était manquant : un modèle par défaut a été généré dans %s",
        login_template,
    )


_ensure_login_template()


def _env_flag(name: str, default: str = "0") -> bool:
    value = os.getenv(name, default)
    return value.lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: Optional[int] = None) -> int:
    """Return an integer value from the environment bounded between ``minimum`` and ``maximum``."""

    raw_value = os.getenv(name)
    if raw_value is None:
        value = default
    else:
        try:
            value = int(raw_value)
        except ValueError as exc:
            raise ValueError(f"{name} doit être un entier") from exc
    value = max(value, minimum)
    if maximum is not None:
        value = min(value, maximum)
    return value


def _env_float(name: str) -> float | None:
    """Return a floating point value from the environment when defined."""

    raw_value = os.getenv(name)
    if raw_value is None:
        return None
    try:
        return float(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} doit être un nombre") from exc


def _get_webhook_redis_url() -> str | None:
    url = os.getenv("WEBHOOK_REDIS_URL") or os.getenv("REDIS_URL")
    if url:
        return url
    broker_url = getattr(celery_app.conf, "broker_url", None)
    if isinstance(broker_url, str) and broker_url.startswith("redis://"):
        return broker_url
    return None


def _get_webhook_redis_client():
    global WEBHOOK_REDIS_CLIENT
    if WEBHOOK_REDIS_CLIENT is not None:
        return WEBHOOK_REDIS_CLIENT

    redis_url = _get_webhook_redis_url()
    if not redis_url:
        return None

    try:
        import redis
    except ImportError:  # pragma: no cover - optional dependency
        app.logger.debug("Redis client unavailable: package not installed.")
        return None

    socket_options = _redis_socket_options_from_env()
    socket_options.setdefault("socket_keepalive", True)
    socket_options.setdefault(
        "health_check_interval",
        _env_int("WEBHOOK_REDIS_HEALTHCHECK_INTERVAL", 30, minimum=0),
    )
    socket_timeout = _env_float("WEBHOOK_REDIS_SOCKET_TIMEOUT")
    if socket_timeout is not None:
        socket_options.setdefault("socket_timeout", socket_timeout)
    socket_connect_timeout = _env_float("WEBHOOK_REDIS_SOCKET_CONNECT_TIMEOUT")
    if socket_connect_timeout is not None:
        socket_options.setdefault("socket_connect_timeout", socket_connect_timeout)

    try:
        WEBHOOK_REDIS_CLIENT = redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            **socket_options,
        )
        return WEBHOOK_REDIS_CLIENT
    except redis.exceptions.RedisError as exc:  # pragma: no cover - runtime path
        app.logger.warning("Redis webhook client unavailable: %s", exc)
        WEBHOOK_REDIS_CLIENT = None
        return None


def _push_webhook_buffer(event: Dict[str, object]) -> None:
    client = _get_webhook_redis_client()
    if client is not None:
        try:
            client.lpush(WEBHOOK_REDIS_KEY, json.dumps(event, ensure_ascii=False))
            client.ltrim(WEBHOOK_REDIS_KEY, 0, WEBHOOK_EVENT_LIMIT - 1)
            return
        except RedisError as exc:  # pragma: no cover - runtime path
            app.logger.warning("Redis webhook buffer failed: %s", exc)

    with WEBHOOK_EVENT_LOCK:
        WEBHOOK_EVENTS.append(event)


def _load_webhook_buffer(after_id: int = 0) -> List[Dict[str, object]]:
    client = _get_webhook_redis_client()
    if client is not None:
        try:
            raw_items = client.lrange(WEBHOOK_REDIS_KEY, 0, WEBHOOK_EVENT_LIMIT - 1)
            events: List[Dict[str, object]] = []
            for raw in reversed(raw_items):
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                events.append(event)
            if after_id:
                events = [event for event in events if event.get("id", 0) > after_id]
            return events
        except RedisError as exc:  # pragma: no cover - runtime path
            app.logger.warning("Redis webhook buffer read failed: %s", exc)

    with WEBHOOK_EVENT_LOCK:
        events = list(WEBHOOK_EVENTS)
    if after_id:
        events = [event for event in events if event.get("id", 0) > after_id]
    return events


def _mcp_token_valid() -> bool:
    """Return True when the request carries the MCP API token."""

    token = os.getenv("MCP_API_TOKEN")
    if not token:
        return False
    header_token = request.headers.get("X-MCP-Token", "")
    if header_token and header_token == token:
        return True
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer ") and auth_header[7:] == token:
        return True
    return False


def _redis_socket_options_from_env() -> Dict[str, object]:
    """Build a mapping of Redis socket options sourced from environment variables."""

    options: Dict[str, object] = {}

    keepalive_env = os.getenv("CELERY_REDIS_SOCKET_KEEPALIVE")
    if keepalive_env is not None:
        options["socket_keepalive"] = _is_truthy(keepalive_env)

    socket_timeout = _env_float("CELERY_REDIS_SOCKET_TIMEOUT")
    if socket_timeout is not None:
        options["socket_timeout"] = socket_timeout

    socket_connect_timeout = _env_float("CELERY_REDIS_SOCKET_CONNECT_TIMEOUT")
    if socket_connect_timeout is not None:
        options["socket_connect_timeout"] = socket_connect_timeout

    health_check_env = os.getenv("CELERY_REDIS_HEALTH_CHECK_INTERVAL")
    if health_check_env is not None:
        options["health_check_interval"] = _env_int(
            "CELERY_REDIS_HEALTH_CHECK_INTERVAL",
            0,
            minimum=0,
        )

    return options


def _redis_pool_metrics(client: object) -> Dict[str, object]:
    """Return basic connection pool metrics for a redis-py client."""

    pool = getattr(client, "connection_pool", None)
    if pool is None:
        return {}

    in_use = getattr(pool, "_in_use_connections", None)
    created = getattr(pool, "_created_connections", None)
    available = len(getattr(pool, "_available_connections", []) or [])
    metrics: Dict[str, object] = {
        "max_connections": getattr(pool, "max_connections", None),
        "available": available,
    }
    if in_use is not None:
        metrics["in_use"] = in_use
    if created is not None:
        metrics["created"] = created
    return metrics


def _default_parallelism(maximum: int = 8) -> int:
    cpu_count = os.cpu_count() or 1
    return max(1, min(cpu_count, maximum))


def make_celery() -> Celery:
    """Configure the Celery worker used for heavy workloads."""

    eager = _env_flag("CELERY_TASK_ALWAYS_EAGER")

    broker_url = os.getenv("CELERY_BROKER_URL")
    result_backend = os.getenv("CELERY_RESULT_BACKEND")
    pool_limit_env = os.getenv("CELERY_POOL_LIMIT")
    pool_limit_cap = _env_int("CELERY_POOL_LIMIT_CAP", 20, minimum=1)
    if pool_limit_env is not None:
        try:
            pool_limit = max(int(pool_limit_env), 1)
        except ValueError:
            raise ValueError("CELERY_POOL_LIMIT doit être un entier positif") from None
    else:
        pool_limit = _default_parallelism(maximum=8)
    pool_limit = min(pool_limit, pool_limit_cap)

    if eager:
        broker_url = broker_url or "memory://"
        result_backend = result_backend or "cache+memory://"
    else:
        default_redis = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        broker_url = broker_url or default_redis
        result_backend = result_backend or broker_url

    celery_app = Celery("exbootgen", broker=broker_url, backend=result_backend)

    broker_transport_options: Dict[str, object] = {}
    result_transport_options: Dict[str, object] = {}
    redis_max_connections_setting = os.getenv("CELERY_REDIS_MAX_CONNECTIONS")
    redis_max_connections: int | None = None
    if redis_max_connections_setting:
        redis_max_connections = max(min(int(redis_max_connections_setting), pool_limit_cap), 0)

    redis_socket_options = _redis_socket_options_from_env()

    if broker_url and broker_url.startswith("redis://"):
        broker_max_connections = int(os.getenv("CELERY_MAX_CONNECTIONS", str(pool_limit)))
        broker_max_connections = max(min(broker_max_connections, pool_limit_cap), 1)
        broker_transport_options["max_connections"] = broker_max_connections
        broker_transport_options.update(redis_socket_options)
        if redis_max_connections is None:
            redis_max_connections = max(broker_max_connections, 0)
        else:
            redis_max_connections = max(min(redis_max_connections, pool_limit_cap), broker_max_connections)

    if result_backend and result_backend.startswith("redis://"):
        result_max_connections = int(os.getenv("CELERY_RESULT_MAX_CONNECTIONS", str(pool_limit)))
        result_max_connections = max(min(result_max_connections, pool_limit_cap), 1)
        result_transport_options["max_connections"] = result_max_connections
        result_transport_options.update(redis_socket_options)
        if redis_max_connections is None:
            redis_max_connections = max(result_max_connections, 0)
        else:
            redis_max_connections = max(min(redis_max_connections, pool_limit_cap), result_max_connections)

    redis_healthcheck_period = _env_int("CELERY_REDIS_HEALTHCHECK_PERIOD", 60, minimum=60)
    task_ignore_result = _env_flag("CELERY_TASK_IGNORE_RESULT", "1")
    broker_retry_on_startup = _env_flag("CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP", "1")

    celery_app.conf.update(
        task_track_started=True,
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        broker_pool_limit=pool_limit,
        broker_transport_options=broker_transport_options,
        result_backend_transport_options=result_transport_options,
        task_ignore_result=task_ignore_result,
        broker_connection_retry_on_startup=broker_retry_on_startup,
    )
    celery_app.conf.beat_schedule = {
        "dispatch-due-schedules-every-minute": {
            "task": "schedule.dispatch_due",
            "schedule": crontab(),  # every minute
        },
        "redis-healthcheck-every-minute": {
            "task": "tasks.redis_healthcheck",
            "schedule": redis_healthcheck_period,
        },
        "publish-pending-videos-every-five-minutes": {
            "task": "videos.dispatch_pending",
            "schedule": _env_int("VIDEO_DISPATCH_PERIOD_SECONDS", 300, minimum=60),
        },
    }

    if redis_max_connections is not None and redis_max_connections > 0:
        celery_app.conf.redis_max_connections = redis_max_connections

    if eager:
        celery_app.conf.task_always_eager = True
        celery_app.conf.task_eager_propagates = True

    return celery_app


celery_app = make_celery()
_INITIAL_TASK_ALWAYS_EAGER = bool(getattr(celery_app.conf, "task_always_eager", False))
_INITIAL_TASK_EAGER_PROPAGATES = bool(
    getattr(celery_app.conf, "task_eager_propagates", False)
)

_TASK_QUEUE_LOCK = Lock()
_TASK_QUEUE_DISABLED = False
_REDIS_HEALTH_FAILURES = 0
_REDIS_HEALTH_LOCK = Lock()


def _is_task_queue_disabled() -> bool:
    with _TASK_QUEUE_LOCK:
        return _TASK_QUEUE_DISABLED


def _disable_task_queue(reason: str | Exception) -> None:
    """Disable the distributed task queue after a fatal connection error."""

    global _TASK_QUEUE_DISABLED
    with _TASK_QUEUE_LOCK:
        if _TASK_QUEUE_DISABLED:
            return
        _TASK_QUEUE_DISABLED = True

    celery_app.conf.task_always_eager = True
    celery_app.conf.task_eager_propagates = True
    app.logger.warning(
        "Task queue disabled after failure (%s). Background jobs will now run locally until the application is restarted.",
        reason,
    )


def _record_redis_health_failure(reason: str) -> int:
    """Track consecutive Redis healthcheck failures."""

    global _REDIS_HEALTH_FAILURES
    with _REDIS_HEALTH_LOCK:
        _REDIS_HEALTH_FAILURES += 1
        return _REDIS_HEALTH_FAILURES


def _reset_redis_health_failures() -> None:
    global _REDIS_HEALTH_FAILURES
    with _REDIS_HEALTH_LOCK:
        _REDIS_HEALTH_FAILURES = 0


def _reset_task_queue_state_for_testing() -> None:  # pragma: no cover - test helper
    """Re-enable the task queue; used exclusively by the unit test suite."""

    global _TASK_QUEUE_DISABLED
    with _TASK_QUEUE_LOCK:
        _TASK_QUEUE_DISABLED = False

    celery_app.conf.task_always_eager = _INITIAL_TASK_ALWAYS_EAGER
    celery_app.conf.task_eager_propagates = _INITIAL_TASK_EAGER_PROPAGATES


job_store = create_job_store()
_schedule_reports_lock = Lock()
_schedule_reports: Dict[str, Dict[str, object]] = {}
_schedule_entry_jobs: Dict[str, str] = {}

AUTOPLAN_SUBJECT_RULES: Dict[str, Dict[str, object]] = {
    "certification_presentation": {"add_image": False, "link_mode": "slug"},
    "preparation_methodology": {"add_image": True, "link_mode": "generated_test"},
    "career_impact": {"add_image": False, "link_mode": "slug"},
    "experience_testimony": {"add_image": True, "link_mode": "generated_test"},
    "engagement_community": {"add_image": False, "link_mode": "generated_test"},
}

QUEUE_EXCEPTIONS = (CeleryError, OperationalError, ConnectionError, OSError, RedisError)

# Enregistrement des blueprints
app.register_blueprint(dom_bp, url_prefix="/modules")
app.register_blueprint(module_blueprints_bp, url_prefix="/blueprints")
app.register_blueprint(move_bp, url_prefix="/move")
app.register_blueprint(reloc_bp, url_prefix="/reloc")
app.register_blueprint(pdf_bp, url_prefix="/pdf")
app.register_blueprint(quest_bp, url_prefix="/quest")
app.register_blueprint(edit_question_bp, url_prefix="/edit-question")
app.register_blueprint(articles_bp, url_prefix="/articles")
app.register_blueprint(hol_bp)


@app.route("/x/callback")
def x_callback() -> str:
    """Expose the X OAuth 2.0 redirect endpoint at the application root."""

    return render_x_callback()

# Définition de l'ordre des niveaux de difficulté
DIFFICULTY_LEVELS = ["easy", "medium", "hard"]
MCP_POPULATE_DISTRIBUTION = {
    "easy": {
        "qcm": {"no": 5, "scenario": 0, "scenario-illustrated": 0},
        "truefalse": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
        "matching": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
        "drag-n-drop": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
    },
    "medium": {
        "qcm": {"no": 15, "scenario": 5, "scenario-illustrated": 0},
        "truefalse": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
        "matching": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
        "drag-n-drop": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
    },
    "hard": {
        "qcm": {"no": 0, "scenario": 5, "scenario-illustrated": 0},
        "truefalse": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
        "matching": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
        "drag-n-drop": {"no": 0, "scenario": 0, "scenario-illustrated": 0},
    },
}
MCP_POPULATE_MIN_QUESTIONS = 40
MCP_POPULATE_MAX_QUESTIONS = 440


def _is_truthy(value: Optional[object]) -> bool:
    """Interpret common truthy strings and booleans.

    Returns ``True`` for values such as ``"true"``, ``"1"``, ``"on"`` or the
    boolean ``True``.
    """

    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}

def _normalise_distribution(
    raw_distribution: Optional[object],
) -> Optional[Dict[str, Dict[str, Dict[str, int]]]]:
    """Convert an arbitrary object into a normalised distribution mapping.

    Returns ``None`` when the payload cannot be interpreted, allowing callers to
    fall back to the default configuration defined in :mod:`config`.
    """

    if raw_distribution is None:
        return None

    if isinstance(raw_distribution, str):
        try:
            raw_distribution = json.loads(raw_distribution)
        except ValueError:
            app.logger.warning(
                "Distribution fournie invalide : impossible de parser le JSON, utilisation de la configuration par défaut.",
            )
            return None

    if not isinstance(raw_distribution, dict):
        return None

    cleaned: Dict[str, Dict[str, Dict[str, int]]] = {}
    for difficulty, question_types in raw_distribution.items():
        if not isinstance(question_types, dict):
            continue
        for question_type, scenarios in question_types.items():
            if not isinstance(scenarios, dict):
                continue
            for scenario, value in scenarios.items():
                try:
                    count = int(value)
                except (TypeError, ValueError):
                    count = 0
                cleaned.setdefault(difficulty, {}).setdefault(question_type, {})[
                    scenario
                ] = max(count, 0)

    return cleaned or None


class DomainProgress:
    """Cache question counts for a domain during population jobs."""

    def __init__(self, domain_id: int) -> None:
        self.domain_id = domain_id
        total, categories = db.get_domain_question_snapshot(domain_id)
        self._total = total
        self._categories = categories

    def total_questions(self) -> int:
        return self._total

    def category_total(self, difficulty: str, qtype: str, scenario: str) -> int:
        return self._categories.get((difficulty, qtype, scenario), 0)

    def record_insertion(self, difficulty: str, qtype: str, scenario: str, imported: int) -> None:
        if imported <= 0:
            return
        key = (difficulty, qtype, scenario)
        self._categories[key] = self._categories.get(key, 0) + imported
        self._total += imported


# Fonction pour tirer aléatoirement 0,1 ou 2 domaines secondaires
# Probabilités : 50% → 0, 30% → 1, 20% → 2
def pick_secondary_domains(all_domains, primary_domain):
    candidates = [d for d in all_domains if d != primary_domain]
    r = random.random()
    if r < 0.5:
        count = 0
    elif r < 0.8:
        count = 1
    else:
        count = 2
    # Assurer que count <= len(candidates)
    count = min(count, len(candidates))
    return random.sample(candidates, k=count)

@app.route("/")
def home():
    return render_template("home.html")


@app.route("/dashboard")
def dashboard():
    today = datetime.utcnow().date()
    start_param = request.args.get("start")
    end_param = request.args.get("end")
    plan_param = request.args.get("plan")
    cert_param = request.args.get("cert_id")
    context_param = (request.args.get("context") or "global").strip().lower()
    user_param_raw = (request.args.get("user") or "").strip()
    user_id_param = request.args.get("user_id")

    def _parse_date(value, fallback):
        if not value:
            return fallback
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            return fallback

    end_date = _parse_date(end_param, today)
    start_date = _parse_date(start_param, end_date - timedelta(days=29))

    start_dt = datetime.combine(start_date, dt_time.min)
    end_dt = datetime.combine(end_date, dt_time.max)

    plan = None
    if plan_param and plan_param != "all":
        try:
            plan = int(plan_param)
        except ValueError:
            plan = None

    cert_id = None
    if cert_param:
        try:
            cert_id = int(cert_param)
        except ValueError:
            cert_id = None

    context_mode = context_param if context_param in {"global", "user"} else "global"
    user_param = user_param_raw if context_mode == "user" else ""
    if context_mode != "user":
        user_id_param = None

    dashboard_snapshot = db.get_dashboard_snapshot(
        start_dt,
        end_dt,
        plan=plan,
        cert_id=cert_id,
        user_query=user_param or None,
    )
    user_matches = []
    selected_user_id = None
    if user_id_param:
        try:
            selected_user_id = int(user_id_param)
        except ValueError:
            selected_user_id = None
    if user_param and selected_user_id is None:
        user_matches = db.search_users(user_param, limit=8)
        if len(user_matches) == 1:
            selected_user_id = user_matches[0]["id"]

    user_snapshot = None
    if selected_user_id is not None:
        user_snapshot = db.get_user_dashboard_snapshot(
            selected_user_id, start_dt, end_dt, cert_id=cert_id
        )
    certifications = db.get_public_certifications()
    plan_options = [
        {"value": "all", "label": "Tous les plans"},
        {"value": 0, "label": "Free"},
        {"value": 1, "label": "Basic"},
        {"value": 2, "label": "Standard"},
        {"value": 3, "label": "Pro"},
        {"value": 4, "label": "Gold"},
    ]

    def _format_number(value):
        if value is None:
            return "0"
        if isinstance(value, float):
            return f"{value:,.1f}".replace(",", " ").replace(".0", "")
        return f"{value:,}".replace(",", " ")

    def _format_currency(value):
        return f"€{_format_number(value)}"

    guest_metrics = dashboard_snapshot.get("guests", {})
    kpis = dashboard_snapshot["kpis"]
    formatted_kpis = {
        "active_users": _format_number(kpis["active_users"]),
        "new_users": _format_number(kpis["new_users"]),
        "conversion_rate": f"{kpis['conversion_rate']:.1f}%",
        "completed_exams": _format_number(kpis["completed_exams"]),
        "revenue": _format_currency(kpis["revenue"]),
        "engagement": f"{kpis['engagement']:.1f}",
        "guest_users": _format_number(guest_metrics.get("new_users")),
        "guest_active": _format_number(guest_metrics.get("active_users")),
        "guest_sessions": _format_number(guest_metrics.get("sessions")),
        "guest_completed_exams": _format_number(guest_metrics.get("completed_exams")),
    }

    performance = dashboard_snapshot["performance"]
    avg_exam_duration = performance["avg_exam_duration"]
    performance["avg_exam_duration_display"] = (
        f"{avg_exam_duration:.0f} min" if avg_exam_duration is not None else "—"
    )
    performance["completion_rate_display"] = f"{performance['completion_rate']:.1f}%"
    performance["completion_rate_percent"] = min(performance["completion_rate"], 100)
    performance["avg_exam_duration_percent"] = min(
        (avg_exam_duration / 120 * 100) if avg_exam_duration else 0, 100
    )

    acquisition = {
        "new_users": _format_number(dashboard_snapshot["acquisition"]["new_users"]),
        "returning_users": _format_number(dashboard_snapshot["acquisition"]["returning_users"]),
        "active_subscriptions": _format_number(
            dashboard_snapshot["acquisition"]["active_subscriptions"]
        ),
    }
    acquisition_metrics = dashboard_snapshot["acquisition"]
    new_users = acquisition_metrics["new_users"]
    returning_users = acquisition_metrics["returning_users"]
    active_subscriptions = acquisition_metrics["active_subscriptions"]
    acquisition_total = new_users + returning_users
    acquisition_breakdown = {
        "new_percent": round((new_users / acquisition_total * 100) if acquisition_total else 0, 1),
        "returning_percent": round(
            (returning_users / acquisition_total * 100) if acquisition_total else 0, 1
        ),
    }
    funnel_max = max(new_users, active_subscriptions, kpis["completed_exams"], 1)
    acquisition_funnel = {
        "new_percent": round((new_users / funnel_max * 100), 1),
        "active_percent": round((active_subscriptions / funnel_max * 100), 1),
        "completed_percent": round((kpis["completed_exams"] / funnel_max * 100), 1),
    }

    def _with_percent(values, key):
        max_value = max((item.get(key) or 0 for item in values), default=0)
        for item in values:
            value = item.get(key) or 0
            item["percent"] = round((value / max_value * 100) if max_value else 0, 1)
        return values

    def _with_pie(values, key):
        palette = ["#7cf7ff", "#47f5c0", "#f472b6", "#38bdf8", "#a78bfa"]
        total = sum(item.get(key) or 0 for item in values)
        running = 0.0
        for idx, item in enumerate(values):
            value = item.get(key) or 0
            share = (value / total * 100) if total else 0
            if idx == len(values) - 1:
                end = 100 if total else 0
            else:
                end = min(running + round(share, 1), 100)
            item["share_percent"] = round(share, 1) if total else 0
            item["slice_start"] = round(running, 1)
            item["slice_end"] = round(end, 1)
            item["slice_color"] = palette[idx % len(palette)]
            running = end
        return values

    locations = _with_percent(dashboard_snapshot["locations"], "total")
    performance["completions_by_cert"] = _with_percent(
        performance["completions_by_cert"], "completions"
    )
    cert_popularity = _with_percent(dashboard_snapshot["cert_popularity"], "user_count")
    performance["completions_by_cert"] = _with_pie(
        performance["completions_by_cert"], "completions"
    )
    cert_popularity = _with_pie(cert_popularity, "user_count")

    top_cert = performance["completions_by_cert"][0] if performance["completions_by_cert"] else None
    insights = [
        {
            "title": "Rétention des utilisateurs",
            "description": (
                f"{(returning_users / acquisition_total * 100):.1f}% des utilisateurs actifs "
                "sont récurrents sur la période."
            )
            if acquisition_total
            else "Aucune récurrence détectée sur la période sélectionnée.",
        },
        {
            "title": "Certification en tendance",
            "description": (
                f"{top_cert['name']} concentre {top_cert['completions']} examens complétés."
                if top_cert
                else "Aucune certification complétée sur la période."
            ),
        },
        {
            "title": "Engagement moyen",
            "description": (
                f"{kpis['engagement']:.1f} sessions par utilisateur actif en moyenne."
            ),
        },
    ]

    user_view = None
    if user_snapshot:
        profile = user_snapshot["profile"]
        user_kpis = user_snapshot["kpis"]
        user_view = {
            "profile": {
                "id": profile["id"],
                "name": profile["name"],
                "email": profile["email"],
                "plan": profile["plan"],
                "account_type": profile["account_type"] or "—",
            },
            "kpis": {
                "sessions": _format_number(user_kpis["sessions"]),
                "assigned_exams": _format_number(user_kpis["assigned_exams"]),
                "completed_exams": _format_number(user_kpis["completed_exams"]),
                "completion_rate": f"{user_kpis['completion_rate']:.1f}%",
                "avg_exam_duration": (
                    f"{user_kpis['avg_exam_duration']:.0f} min"
                    if user_kpis["avg_exam_duration"] is not None
                    else "—"
                ),
                "active_subscription": "Actif" if user_kpis["active_subscription"] else "Inactif",
            },
            "completion_rate_percent": min(user_kpis["completion_rate"], 100),
        }

        user_view["session_timeline"] = _with_percent(
            [
                {
                    "day": item["day"].strftime("%Y-%m-%d")
                    if isinstance(item["day"], (datetime, date))
                    else str(item["day"]),
                    "total": item["total"],
                }
                for item in user_snapshot["session_timeline"]
            ],
            "total",
        )
        user_view["exam_types"] = _with_percent(user_snapshot["exam_types"], "total")
        user_view["completions_by_cert"] = _with_percent(
            user_snapshot["completions_by_cert"], "completions"
        )
        score_breakdown = user_snapshot.get("score_breakdown") or []
        user_view["score_breakdown"] = _with_pie(score_breakdown, "total")
        avg_score = user_snapshot.get("avg_score")
        user_view["avg_score_display"] = (
            f"{avg_score:.1f}%" if avg_score is not None else "—"
        )
        scores_by_cert = []
        for cert in user_snapshot["completions_by_cert"]:
            avg_cert_score = cert.get("avg_score")
            if avg_cert_score is not None:
                scores_by_cert.append(
                    {
                        "name": cert["name"],
                        "avg_score_display": f"{avg_cert_score:.1f}%",
                    }
                )
        user_view["scores_by_cert"] = scores_by_cert

    user_select_options = []
    if user_matches:
        user_select_options.extend(user_matches)
    elif user_snapshot:
        profile = user_snapshot["profile"]
        user_select_options.append(
            {
                "id": profile["id"],
                "name": profile["name"],
                "email": profile["email"],
                "plan": profile.get("plan"),
                "account_type": profile.get("account_type"),
            }
        )

    plan_labels = {
        0: "Free",
        1: "Basic",
        2: "Standard",
        3: "Pro",
        4: "Gold",
    }
    top_users = []
    for user in dashboard_snapshot["top_users"]:
        last_activity = user["last_activity"]
        top_users.append(
            {
                "name": user["name"],
                "email": user["email"],
                "sessions": _format_number(user["sessions"]),
                "exams_completed": _format_number(user["exams_completed"]),
                "last_activity_display": last_activity.strftime("%Y-%m-%d %H:%M")
                if isinstance(last_activity, datetime)
                else "—",
                "plan_label": plan_labels.get(user["plan"], "—"),
                "top_cert": user.get("top_cert") or "—",
                "top_cert_completions": _format_number(user.get("top_cert_completions") or 0),
            }
        )

    return render_template(
        "dashboard.html",
        certifications=certifications,
        plan_options=plan_options,
        selected_plan=plan_param or "all",
        selected_cert=cert_id,
        selected_user=user_param,
        selected_user_id=selected_user_id,
        context_mode=context_mode,
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
        kpis=formatted_kpis,
        acquisition=acquisition,
        acquisition_breakdown=acquisition_breakdown,
        acquisition_funnel=acquisition_funnel,
        performance=performance,
        locations=locations,
        cert_popularity=cert_popularity,
        top_users=top_users,
        insights=insights,
        user_matches=user_matches,
        user_snapshot=user_view,
        user_select_options=user_select_options,
    )


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(str(BASE_DIR / "static"), "favicon.svg", mimetype="image/svg+xml")


@app.route("/schedule")
def schedule():
    """Display the planning calendar for social posts and articles."""

    return render_template("schedule.html")


def _normalise_schedule_status(status: str | None) -> str:
    if not status:
        return "queued"
    status = str(status).lower()
    if status in {"success", "succeeded", "completed"}:
        return "succeeded"
    if status in {"failed", "error"}:
        return "failed"
    if status in {"running", "in_progress"}:
        return "running"
    if status == "partial":
        return "partial"
    return status


def _summarise_schedule_entry(entry: Dict[str, object]) -> str:
    provider = entry.get("providerName") or "Provider"
    cert = entry.get("certName") or "Certification"
    subject = entry.get("subjectLabel") or entry.get("subject") or "Sujet"
    content = entry.get("contentTypeLabel") or entry.get("contentType") or "Contenu"
    time_of_day = entry.get("time") or "Heure non précisée"
    return f"{time_of_day} • {provider} · {cert} ({subject} – {content})"


def _register_schedule_job(date: str, job_id: str, entries: List[dict]) -> None:
    """Track the latest job id and queued entries for a given day."""

    with _schedule_reports_lock:
        for entry in entries:
            entry_id = entry.get("id")
            if entry_id:
                _schedule_entry_jobs[str(entry_id)] = job_id

        _schedule_reports[date] = {
            "job_id": job_id,
            "status": "queued",
            "entries": [
                {
                    "id": entry.get("id"),
                    "status": _normalise_schedule_status(entry.get("status")),
                    "message": _summarise_schedule_entry(entry),
                    "channels": entry.get("channels") or [],
                    "channel_results": {},
                }
                for entry in entries
            ],
            "updated_at": datetime.now().isoformat(),
        }


def _update_schedule_report(
    date: str,
    entry: Dict[str, object],
    status: str,
    *,
    message: str | None = None,
    channel_results: Dict[str, Dict[str, object]] | None = None,
    summary: str | None = None,
) -> None:
    """Update cached report data for a specific entry within a day."""

    with _schedule_reports_lock:
        report = _schedule_reports.setdefault(date, {"entries": [], "status": "running"})
        entry_id = entry.get("id")
        message = message or _summarise_schedule_entry(entry)
        found = False
        for item in report["entries"]:
            if entry_id and item.get("id") == entry_id:
                item.update(
                    {
                        "status": _normalise_schedule_status(status),
                        "message": message,
                        "channels": entry.get("channels") or [],
                        "job_id": _schedule_entry_jobs.get(str(entry_id)),
                        "channel_results": channel_results or item.get("channel_results") or {},
                        "result_summary": summary or item.get("result_summary"),
                    }
                )
                found = True
                break
        if not found:
            report["entries"].append(
                {
                    "id": entry_id,
                    "status": _normalise_schedule_status(status),
                    "message": message,
                    "channels": entry.get("channels") or [],
                    "job_id": _schedule_entry_jobs.get(str(entry_id)),
                    "channel_results": channel_results or {},
                    "result_summary": summary,
                }
            )
        report["status"] = _normalise_schedule_status(status)
        report["updated_at"] = datetime.now().isoformat()


def _finalise_schedule_report(date: str, status: str, counters: Dict[str, int]) -> None:
    """Record the final status of a schedule job."""

    with _schedule_reports_lock:
        report = _schedule_reports.setdefault(date, {"entries": []})
        report["status"] = _normalise_schedule_status(status)
        report["summary"] = {
            "processed": counters.get("processed", 0),
            "succeeded": counters.get("succeeded", 0),
            "failed": counters.get("failed", 0),
            "partial": counters.get("partial", 0),
        }
        report["updated_at"] = datetime.now().isoformat()


def _attach_job_metadata(entries: List[dict]) -> List[dict]:
    """Attach cached job information to entries."""

    with _schedule_reports_lock:
        for entry in entries:
            entry_id = entry.get("id")
            if entry_id and str(entry_id) in _schedule_entry_jobs:
                entry["jobId"] = _schedule_entry_jobs[str(entry_id)]
    return entries


def _build_schedule_reports(entries: List[dict]) -> Dict[str, Dict[str, object]]:
    """Combine cached report data with the current state of schedule entries."""

    grouped: Dict[str, List[dict]] = {}
    for entry in entries:
        day = entry.get("day")
        if not isinstance(day, str):
            continue
        grouped.setdefault(day, []).append(entry)

    with _schedule_reports_lock:
        reports: Dict[str, Dict[str, object]] = {
            day: dict(report) for day, report in _schedule_reports.items()
        }

    for day, day_entries in grouped.items():
        current = reports.get(day, {"entries": []})
        entries_payload = []
        summary = {"succeeded": 0, "failed": 0, "pending": 0, "running": 0, "partial": 0}

        for entry in day_entries:
            status = _normalise_schedule_status(entry.get("status"))
            job_id = entry.get("jobId") or entry.get("job_id")
            message = _summarise_schedule_entry(entry)
            existing_entry = next(
                (item for item in current.get("entries", []) if item.get("id") == entry.get("id")), None
            )
            if existing_entry:
                message = existing_entry.get("message") or message
                job_id = job_id or existing_entry.get("job_id")
            entries_payload.append(
                {
                    "id": entry.get("id"),
                    "status": status,
                    "message": message,
                    "job_id": job_id,
                    "channels": entry.get("channels") or [],
                    "channel_results": (existing_entry or {}).get("channel_results") or entry.get("channel_results") or {},
                    "result_summary": (existing_entry or {}).get("result_summary") or entry.get("resultSummary") or entry.get("summary"),
                    "last_run_at": entry.get("lastRunAt"),
                }
            )
            if status == "succeeded":
                summary["succeeded"] += 1
            elif status == "failed":
                summary["failed"] += 1
            elif status == "running":
                summary["running"] += 1
            elif status == "partial":
                summary["partial"] += 1
            else:
                summary["pending"] += 1

        overall_status = "succeeded"
        if summary["failed"] > 0:
            overall_status = "failed"
        elif summary["partial"] > 0:
            overall_status = "partial"
        elif summary["running"] > 0:
            overall_status = "running"
        elif summary["pending"] == len(entries_payload):
            overall_status = "queued"

        reports[day] = {
            **current,
            "entries": entries_payload,
            "summary": summary,
            "status": overall_status,
        }

    return reports


def _serialise_schedule_note(note_text: str, add_image: bool, meta: Dict[str, object] | None = None) -> str:
    """Serialize schedule note content along with media toggle metadata."""

    payload: Dict[str, object] = {"text": note_text, "addImage": add_image}
    if meta:
        payload["meta"] = meta
    try:
        return json.dumps(payload)
    except TypeError:
        return note_text


@app.route("/schedule/api", methods=["GET"])
def schedule_list():
    """Return all persisted schedule entries."""

    try:
        entries = db.get_schedule_entries()
    except Exception as exc:  # pragma: no cover - defensive path
        app.logger.exception("Impossible de charger les planifications")
        return jsonify({"error": str(exc)}), 500
    enriched = _attach_job_metadata(entries)
    reports = _build_schedule_reports(enriched)
    return jsonify({"entries": enriched, "reports": reports})


def _schedule_entry_datetime(entry: Dict[str, object]) -> datetime | None:
    """Return the combined datetime of a schedule entry."""

    day = entry.get("day")
    time_of_day = entry.get("time")
    if not isinstance(day, str) or not isinstance(time_of_day, str):
        return None

    try:
        planned_day = date.fromisoformat(day)
        planned_time = dt_time.fromisoformat(time_of_day)
    except ValueError:
        return None

    return datetime.combine(planned_day, planned_time)


def _autoplan_subject_rule(subject: str | None) -> Dict[str, object]:
    """Return scheduling policy for a social subject."""

    default_rule: Dict[str, object] = {"add_image": True, "link_mode": "generated_test"}
    if not subject:
        return default_rule
    return AUTOPLAN_SUBJECT_RULES.get(subject, default_rule)


def _build_examboot_slug_url(provider_id: int, certification_id: int) -> str:
    """Build https://examboot.net/en/{provider_name}/{course_slug} from DB values."""

    conn = db.get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT p.name AS provider_name, c.slug AS course_slug
            FROM courses c
            JOIN provs p ON p.id = c.prov
            WHERE c.id = %s AND p.id = %s
            """,
            (certification_id, provider_id),
        )
        row = cursor.fetchone()
    finally:
        cursor.close()
        conn.close()

    provider_name = (row or {}).get("provider_name") if isinstance(row, dict) else None
    course_slug = (row or {}).get("course_slug") if isinstance(row, dict) else None
    if not provider_name or not course_slug:
        raise ValueError("Impossible de construire le lien slug (provider/slug introuvable).")

    return f"https://examboot.net/en/{quote(str(provider_name).strip())}/{quote(str(course_slug).strip())}"


def _generate_auto_schedule(
    certifications: List[dict],
    *,
    carousel_topics: List[dict] | None = None,
    today: date | None = None,
    rng: random.Random | None = None,
) -> List[dict]:
    """Create a full-month plan with social, article and weekly carousel slots."""

    if not certifications:
        raise ValueError("Au moins une certification publiée est requise.")

    randomizer = rng or random.Random()
    base_date = today or date.today()
    start = date(base_date.year, base_date.month, 1)
    days_in_month = monthrange(start.year, start.month)[1]
    days = [start + timedelta(days=offset) for offset in range(days_in_month)]

    subject_labels = {
        "certification_presentation": "Présentation de certification",
        "preparation_methodology": "Méthodologie & préparation",
        "career_impact": "Impact carrière",
        "experience_testimony": "Retour d'expérience",
        "engagement_community": "Engagement communauté",
    }
    mandatory_subjects = ["certification_presentation", "preparation_methodology", "career_impact"]
    subject_caps = {"experience_testimony": 2, "engagement_community": 3}
    subject_counts = {key: 0 for key in subject_labels}

    article_days: set[date] = {day for idx, day in enumerate(days) if idx % 2 == 0}
    forced_subjects: dict[date, str] = {}
    candidate_days = list(article_days) or list(days)
    randomizer.shuffle(candidate_days)

    for subject in mandatory_subjects:
        if not candidate_days:
            candidate_days = list(days)
            randomizer.shuffle(candidate_days)
        chosen_day = candidate_days.pop()
        forced_subjects[chosen_day] = subject
        article_days.add(chosen_day)
        subject_counts[subject] += 1

    def _pick_subject() -> str:
        available = []
        for subject in subject_labels:
            cap = subject_caps.get(subject)
            if cap is not None and subject_counts[subject] >= cap:
                continue
            available.append(subject)
        if not available:
            return "preparation_methodology"
        return randomizer.choice(available)

    def _choose_certification() -> dict:
        return randomizer.choice(certifications)

    entries: List[dict] = []
    social_time_slots = ["08:45", "10:30", "14:00", "17:20"]
    article_time_slots = ["11:45", "15:15", "19:00"]

    for day in days:
        subject = forced_subjects.get(day) or _pick_subject()
        subject_counts[subject] += 1 if day not in forced_subjects else 0
        cert = _choose_certification()
        provider_id = (
            cert.get("provider_id")
            or cert.get("providerId")
            or cert.get("prov")
            or cert.get("provider")
        )
        provider_name = cert.get("provider_name") or cert.get("providerName") or cert.get("provider") or "Provider"
        cert_id = cert.get("id") or cert.get("certId")
        cert_name = cert.get("name") or cert.get("certName") or "Certification"

        subject_rule = _autoplan_subject_rule(subject)
        entries.append(
            {
                "id": uuid.uuid4().hex,
                "day": day.isoformat(),
                "time": randomizer.choice(social_time_slots),
                "providerId": provider_id,
                "providerName": provider_name,
                "certId": cert_id,
                "certName": cert_name,
                "subject": subject,
                "subjectLabel": subject_labels[subject],
                "contentType": "post_social",
                "contentTypeLabel": "Post court (social)",
                "channels": ["linkedin", "x"],
                "link": "",
                "note": f"Planification automatique ({subject_labels[subject]}).",
                "addImage": bool(subject_rule.get("add_image", True)),
                "status": "queued",
            }
        )

        if day in article_days:
            entries.append(
                {
                    "id": uuid.uuid4().hex,
                    "day": day.isoformat(),
                    "time": randomizer.choice(article_time_slots),
                    "providerId": provider_id,
                    "providerName": provider_name,
                    "certId": cert_id,
                    "certName": cert_name,
                    "subject": subject,
                    "subjectLabel": subject_labels[subject],
                    "contentType": "article_long",
                    "contentTypeLabel": "Article long",
                    "channels": ["article"],
                    "link": "",
                    "note": "Planification automatique – article long.",
                    "addImage": True,
                    "status": "queued",
                }
            )

    available_topics = list(carousel_topics or [])
    randomizer.shuffle(available_topics)
    if available_topics:
        weeks: dict[tuple[int, int], list[date]] = {}
        for day in days:
            weeks.setdefault((day.isocalendar().year, day.isocalendar().week), []).append(day)

        carousel_time_slots = ["09:15", "13:30", "16:45"]
        for _week_key, week_days in sorted(weeks.items(), key=lambda item: item[1][0]):
            if not available_topics:
                break
            topic = available_topics.pop()
            chosen_day = randomizer.choice(week_days)
            cert = _choose_certification()
            provider_id = (
                cert.get("provider_id")
                or cert.get("providerId")
                or cert.get("prov")
                or cert.get("provider")
            )
            provider_name = cert.get("provider_name") or cert.get("providerName") or cert.get("provider") or "Provider"
            cert_id = cert.get("id") or cert.get("certId")
            cert_name = cert.get("name") or cert.get("certName") or "Certification"
            topic_label = (topic.get("topic") or "").strip()
            question = (topic.get("question_to_address") or "").strip()
            topic_id = topic.get("id")
            if not topic_label or not question or topic_id is None:
                continue

            entries.append(
                {
                    "id": uuid.uuid4().hex,
                    "day": chosen_day.isoformat(),
                    "time": randomizer.choice(carousel_time_slots),
                    "providerId": provider_id,
                    "providerName": provider_name,
                    "certId": cert_id,
                    "certName": cert_name,
                    "subject": "preparation_methodology",
                    "subjectLabel": "Méthodologie & préparation",
                    "contentType": "carousel_pdf",
                    "contentTypeLabel": "Carousel PDF (LinkedIn)",
                    "channels": ["carousel"],
                    "carouselTopicId": topic_id,
                    "carouselTopicLabel": topic_label,
                    "carouselQuestion": question,
                    "link": "https://examboot.net",
                    "note": f"Planification automatique – carousel: {topic_label}.",
                    "addImage": False,
                    "status": "queued",
                }
            )

    return entries


@app.route("/schedule/api", methods=["POST"])
def schedule_save():
    """Persist a schedule entry."""

    entry = request.get_json() or {}
    entry.setdefault("id", uuid.uuid4().hex)
    entry.setdefault("channels", [])
    entry.setdefault("note", "")
    entry.setdefault("addImage", True)

    add_image = bool(entry.get("addImage", True))
    note_text = entry.get("note") or ""
    entry["addImage"] = add_image
    note_meta = {
        "carousel_topic_id": entry.get("carouselTopicId"),
        "carousel_topic_label": entry.get("carouselTopicLabel"),
        "carousel_question": entry.get("carouselQuestion"),
    }
    entry["note"] = _serialise_schedule_note(note_text, add_image, note_meta)

    required_fields = [
        "day",
        "time",
        "providerId",
        "providerName",
        "certId",
        "certName",
        "subject",
        "subjectLabel",
        "contentType",
        "contentTypeLabel",
    ]
    missing = [field for field in required_fields if not entry.get(field)]
    if missing:
        return jsonify({"error": f"Champs manquants: {', '.join(missing)}"}), 400

    try:
        db.upsert_schedule_entry(entry)
    except Exception as exc:  # pragma: no cover - defensive path
        app.logger.exception("Echec de sauvegarde d'une planification")
        return jsonify({"error": str(exc)}), 500

    return jsonify({"status": "saved", "id": entry["id"]})


@app.route("/schedule/auto-plan", methods=["POST"])
def schedule_auto_plan():
    """Generate and persist a full-month schedule automatically."""

    try:
        public_certs = db.get_public_certifications()
    except Exception as exc:  # pragma: no cover - defensive path
        app.logger.exception("Echec de récupération des certifications publiées")
        return jsonify({"error": f"Chargement des certifications impossible: {exc}"}), 500

    if not public_certs:
        return jsonify({"error": "Aucune certification publiée disponible pour l'auto-planification."}), 400

    try:
        carousel_topics = _fetch_carousel_topics(only_available=True)
    except Exception:
        app.logger.exception("Echec de récupération des sujets carousel disponibles")
        carousel_topics = []

    try:
        generated_entries = _generate_auto_schedule(public_certs, carousel_topics=carousel_topics)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # pragma: no cover - defensive path
        app.logger.exception("Echec de génération automatique du planning")
        return jsonify({"error": "Echec de génération automatique du planning."}), 500

    persisted = 0
    planned_days: set[str] = set()
    for entry in generated_entries:
        add_image = bool(entry.get("addImage", True))
        payload = {
            **entry,
            "addImage": add_image,
            "note": _serialise_schedule_note(
                entry.get("note") or "",
                add_image,
                {
                    "carousel_topic_id": entry.get("carouselTopicId"),
                    "carousel_topic_label": entry.get("carouselTopicLabel"),
                    "carousel_question": entry.get("carouselQuestion"),
                },
            ),
        }
        try:
            db.upsert_schedule_entry(payload)
        except Exception as exc:  # pragma: no cover - defensive path
            app.logger.exception("Echec de sauvegarde d'une planification auto pour le %s", entry.get("day"))
            return (
                jsonify({"error": f"Sauvegarde interrompue après {persisted} entrées : {exc}"}),
                500,
            )
        persisted += 1
        if entry.get("day"):
            planned_days.add(entry["day"])

    return jsonify({"status": "planned", "count": persisted, "days": sorted(planned_days)})


@app.route("/schedule/api/<entry_id>", methods=["DELETE"])
def schedule_delete(entry_id: str):
    """Delete a persisted schedule entry."""

    if not entry_id:
        return jsonify({"error": "Identifiant de planification manquant."}), 400

    try:
        db.delete_schedule_entry(entry_id)
    except Exception as exc:  # pragma: no cover - defensive path
        app.logger.exception("Echec de suppression d'une planification")
        return jsonify({"error": str(exc)}), 500

    return jsonify({"status": "deleted", "id": entry_id})


@app.route("/schedule/retry/<entry_id>", methods=["POST"])
def schedule_retry(entry_id: str):
    """Retry execution of a scheduled entry by enqueuing its day batch."""

    if not entry_id:
        return jsonify({"error": "Identifiant de planification manquant."}), 400

    try:
        entries = db.get_schedule_entries()
    except Exception as exc:  # pragma: no cover - defensive path
        app.logger.exception("Impossible de charger les planifications pour relance")
        return jsonify({"error": str(exc)}), 500

    target = next((entry for entry in entries if str(entry.get("id")) == entry_id), None)
    if not target:
        return jsonify({"error": "Planification introuvable."}), 404

    day = target.get("day")
    if not isinstance(day, str) or not day:
        return jsonify({"error": "Date de planification invalide."}), 400

    day_entries = [entry for entry in entries if entry.get("day") == day]
    if not day_entries:
        return jsonify({"error": "Aucune action planifiée pour cette date."}), 404

    try:
        dispatch = _enqueue_schedule_job(day, day_entries)
    except Exception as exc:  # pragma: no cover - defensive path
        app.logger.exception("Echec de réenfilement de la planification %s", entry_id)
        return jsonify({"error": str(exc)}), 500

    dispatch.update({"date": day, "count": len(day_entries)})
    return jsonify(dispatch)


def _launch_execute_schedule_inline(job_id: str, date: str, entries: List[dict]) -> str:
    """Launch execution of planned actions in a background thread."""

    def _run_inline() -> None:
        context = JobContext(job_store, job_id)
        set_cached_status(job_id, "running")
        initialise_job(
            job_store,
            job_id=job_id,
            description="execute-planning",
            metadata={"date": date, "count": len(entries), "entry_ids": [entry.get("id") for entry in entries]},
        )
        job_store.set_status(job_id, "running")

        try:
            counters = _execute_planned_actions(context, date, entries)
        except Exception as exc:  # pragma: no cover - defensive logging only
            app.logger.exception("Execution planifiée échouée pour le %s", date)
            context.set_status("failed", error=str(exc))
        else:
            if counters.get("failed"):
                context.set_status(
                    "failed",
                    error="Certaines actions planifiées ont échoué.",
                )
            else:
                context.set_status("completed")

    threading.Thread(
        target=_run_inline,
        name=f"execute-planning-{job_id}",
        daemon=True,
    ).start()
    return job_id


def _enqueue_schedule_job(date: str, entries: List[dict], *, job_id: str | None = None) -> Dict[str, str]:
    """Enqueue a schedule execution job using Celery or fallback to inline."""

    job_id = job_id or uuid.uuid4().hex
    _register_schedule_job(date, job_id, entries)

    if _is_task_queue_disabled():
        _launch_execute_schedule_inline(job_id, date, entries)
        return {"status": "queued", "job_id": job_id, "mode": "inline"}

    try:
        async_result = execute_schedule_job.apply_async(args=(date, entries), task_id=job_id)
    except QUEUE_EXCEPTIONS as exc:
        _disable_task_queue(exc)
        _launch_execute_schedule_inline(job_id, date, entries)
        return {"status": "queued", "job_id": job_id, "mode": "inline"}

    if getattr(celery_app.conf, "task_always_eager", False):
        return {"status": "queued", "job_id": job_id, "mode": "eager"}

    return {"status": "queued", "job_id": async_result.id, "mode": "celery"}


def _redis_healthcheck_targets() -> Dict[str, List[str]]:
    targets: Dict[str, List[str]] = {}
    broker_url = getattr(celery_app.conf, "broker_url", None)
    result_backend = getattr(celery_app.conf, "result_backend", None)
    for label, url in (("broker", broker_url), ("result_backend", result_backend)):
        if isinstance(url, str) and url.startswith("redis://"):
            targets.setdefault(url, []).append(label)
    return targets


def run_scheduled_video_publication(
    certification_id: int,
    landing: str,
    content: Optional[str] = None,
    channels: Optional[List[str]] = None,
) -> Dict[str, object]:
    """Generate the clips of a planned entry and publish what can be published.

    Raises when no clip could be produced at all — the scheduler treats that as
    a failed entry. Everything past that point is queue state, not an outage:
    a refused token leaves the clips waiting for the admin, not lost.
    """

    question = db.get_video_question(certification_id)
    if not question:
        raise ValueError("Aucune question ne convient à une vidéo pour cette certification.")

    channels = channels or list(VIDEO_AUTO_CHANNELS) + list(videopub.MANUAL_CHANNELS)
    built = _build_clips_for_channels(question, channels, landing, content=content)

    counters = dispatch_pending_videos() if built["queued"] else {}
    counters["manual"] = len([channel for channel in channels if channel in videopub.MANUAL_CHANNELS])

    return {
        "files": built["files"],
        "question_id": question["id"],
        "publication": counters,
    }


def dispatch_pending_videos(limit: int = 20) -> Dict[str, int]:
    """Publish what is queued, then tell the admin about what needs them.

    Runs on a timer rather than at generation time so an expired token stops
    one clip instead of the whole planned publication, and so a renewed token
    picks the queue back up on its own.
    """

    counters = {"published": 0, "retry": 0, "needs_token": 0, "failed": 0, "manual": 0}

    if not db.video_publications_available():
        return counters

    for row in db.get_due_video_publications(VIDEO_MAX_ATTEMPTS, limit=limit):
        outcome = videopub.publish(
            row["channel"],
            VIDEO_DIR / row["file"],
            row.get("caption") or "",
        )

        status = outcome["status"]
        attempts_left = int(row.get("attempts") or 0) + 1 < VIDEO_MAX_ATTEMPTS

        if status == videopub.STATUS_FAILED and outcome["retryable"] and attempts_left:
            # Worth another go later: keep it queued and count the attempt.
            db.record_video_attempt(row["id"], videopub.STATUS_PENDING, outcome["error"])
            counters["retry"] += 1
            continue

        db.record_video_attempt(row["id"], status, outcome["error"], outcome["external_url"])
        counters[status if status in counters else "failed"] += 1

    notify_video_alerts()

    return counters


def notify_video_alerts() -> int:
    """Email the admin once per publication that is waiting for them."""

    alerts = db.get_unnotified_video_alerts()
    if not alerts:
        return 0

    subject, body = build_failure_notice(
        alerts, console_url=f"{CONSOLE_BASE_URL}/videos" if CONSOLE_BASE_URL else ""
    )

    if not notify_admin(subject, body):
        # Nothing left: the console still shows the alert, and a later SMTP
        # configuration will pick these up rather than lose them.
        return 0

    db.mark_video_alerts_notified([row["id"] for row in alerts])

    return len(alerts)


@celery_app.task(name="videos.dispatch_pending")
def dispatch_pending_videos_task() -> Dict[str, int]:
    """Beat entry point for the publication queue."""

    return dispatch_pending_videos()


@celery_app.task(name="tasks.redis_healthcheck")
def redis_healthcheck() -> Dict[str, object]:
    """Ping Redis targets used by Celery and record pool metrics."""

    targets = _redis_healthcheck_targets()
    if not targets:
        return {"checked": 0, "healthy": 0, "status": "skipped"}

    try:
        import redis
    except ImportError:  # pragma: no cover - optional dependency
        app.logger.debug("Redis healthcheck skipped: redis package not installed.")
        return {"checked": 0, "healthy": 0, "status": "skipped"}

    socket_options = _redis_socket_options_from_env()
    socket_options.setdefault("socket_keepalive", True)
    socket_options.setdefault(
        "health_check_interval",
        _env_int("CELERY_REDIS_HEALTH_CHECK_INTERVAL", 30, minimum=0),
    )
    socket_timeout = _env_float("CELERY_REDIS_SOCKET_TIMEOUT")
    if socket_timeout is not None:
        socket_options.setdefault("socket_timeout", socket_timeout)
    socket_connect_timeout = _env_float("CELERY_REDIS_SOCKET_CONNECT_TIMEOUT")
    if socket_connect_timeout is not None:
        socket_options.setdefault("socket_connect_timeout", socket_connect_timeout)

    healthy = 0
    failures = 0
    for url, labels in targets.items():
        label = "/".join(sorted(labels))
        try:
            client = redis.Redis.from_url(url, decode_responses=True, **socket_options)
            client.ping()
        except redis.exceptions.RedisError as exc:  # pragma: no cover - runtime path
            failures += 1
            failure_count = _record_redis_health_failure(str(exc))
            app.logger.warning(
                "Redis healthcheck failed (%s): %s (failure #%s)",
                label,
                exc,
                failure_count,
            )
            if failure_count >= 3 and not _is_task_queue_disabled():
                _disable_task_queue(str(exc))
        except Exception as exc:  # pragma: no cover - defensive
            failures += 1
            failure_count = _record_redis_health_failure(str(exc))
            app.logger.warning(
                "Redis healthcheck unexpected error (%s): %s (failure #%s)",
                label,
                exc,
                failure_count,
            )
        else:
            healthy += 1
            _reset_redis_health_failures()
            metrics = _redis_pool_metrics(client)
            app.logger.info("Redis healthcheck OK (%s): %s", label, metrics or "{}")

    return {"checked": len(targets), "healthy": healthy, "failed": failures}


def _execute_planned_actions(context: JobContext, date: str, entries: List[dict]) -> Dict[str, int]:
    """Iterate through planned actions and execute all required publications.

    The function logs enough context to audit which pieces of content were sent
    (or failed to send) and returns the final counters so the caller can decide
    whether the overall job succeeded.
    """

    def _shorten(text: str, limit: int = 180) -> str:
        cleaned = " ".join((text or "").split())
        if len(cleaned) <= limit:
            return cleaned
        return cleaned[: limit - 1] + "…"

    context.log(f"Planification du {date}: {len(entries)} action(s) détectée(s).")
    counters: Dict[str, int] = {"processed": 0, "succeeded": 0, "failed": 0, "partial": 0}
    context.update_counters(**counters, date=date)

    def _persist_generated_link(entry_data: dict, link_value: str) -> None:
        payload = {
            **entry_data,
            "link": link_value,
            "note": _serialise_schedule_note(
                entry_data.get("note") or "",
                bool(entry_data.get("addImage", True)),
                {
                    "carousel_topic_id": entry_data.get("carouselTopicId"),
                    "carousel_topic_label": entry_data.get("carouselTopicLabel"),
                    "carousel_question": entry_data.get("carouselQuestion"),
                },
            ),
        }
        try:
            db.upsert_schedule_entry(payload)
        except Exception as exc:  # pragma: no cover - defensive logging only
            context.log(
                f"[{context.job_id}] Impossible de mettre à jour le lien généré pour la planification "
                f"{entry_data.get('id')}: {exc}"
            )

    def _update_entry_status(entry_id: str | None, status: str, *, stamp: bool = False) -> None:
        if not entry_id:
            return
        try:
            db.update_schedule_status(
                [entry_id],
                status,
                last_run_at=datetime.now() if stamp else None,
            )
        except Exception as exc:  # pragma: no cover - defensive logging only
            context.log(
                f"[{context.job_id}] Impossible de mettre à jour le statut '{status}' pour la planification "
                f"{entry_id}: {exc}"
            )

    for index, entry in enumerate(entries, start=1):
        context.wait_if_paused()
        provider_name = entry.get("providerName") or "Provider inconnu"
        cert_name = entry.get("certName") or "Certification inconnue"
        subject = entry.get("subjectLabel") or entry.get("subject") or "Sujet"
        content_label = entry.get("contentTypeLabel") or entry.get("contentType") or "Contenu"
        link = (entry.get("link") or "").strip()
        time_of_day = entry.get("time") or "Heure non précisée"
        allowed_channels = {"article", "linkedin", "x", "carousel", "video"}
        channels = [channel for channel in (entry.get("channels") or []) if channel in allowed_channels]
        attach_image = bool(entry.get("addImage", True))
        if "linkedin" in channels or "x" in channels:
            subject_rule = _autoplan_subject_rule(str(entry.get("subject") or ""))
            attach_image = bool(subject_rule.get("add_image", attach_image))
        elif "carousel" in channels:
            attach_image = False
        entry_id = entry.get("id")

        context.log(
            f"[{index}/{len(entries)}] {provider_name} · {cert_name} "
            f"({subject} – {content_label}) à {time_of_day}"
        )
        context.log(f"Canaux : {', '.join(channels) if channels else 'aucun canal spécifié'}")
        context.log(f"Visuel : {'avec image' if attach_image else 'sans image'}")
        note = entry.get("note")
        if note:
            context.log(f"Note interne : {note}")

        if not channels:
            counters["failed"] += 1
            _update_schedule_report(
                date,
                entry,
                "failed",
                message="Canaux invalides ou manquants : aucun canal reconnu.",
                channel_results={},
                summary="Aucun canal valide.",
            )
            _update_entry_status(entry_id, "failed", stamp=True)
            counters["processed"] += 1
            context.update_counters(**counters, date=date)
            continue

        _update_schedule_report(date, entry, "running", message="Action en cours d'exécution.")
        try:
            provider_id = int(entry.get("providerId"))
            cert_id = int(entry.get("certId"))
        except (TypeError, ValueError):
            counters["failed"] += 1
            _update_entry_status(entry_id, "failed", stamp=True)
            context.log("IDs provider/certification invalides : action ignorée.")
            _update_schedule_report(
                date,
                entry,
                "failed",
                message="IDs provider/certification invalides : action ignorée.",
            )
            counters["processed"] += 1
            context.update_counters(**counters, date=date)
            continue

        generated_link = False
        link_mode = "generated_test"
        if "carousel" in channels:
            link_mode = "homepage"
        elif "linkedin" in channels or "x" in channels:
            subject_rule = _autoplan_subject_rule(str(entry.get("subject") or ""))
            link_mode = str(subject_rule.get("link_mode") or "generated_test")

        try:
            if link_mode == "homepage":
                link = "https://examboot.net"
            elif link_mode == "slug":
                link = _build_examboot_slug_url(provider_id, cert_id)
            else:
                link, generated_link = ensure_exam_url(cert_id, link)
        except ExambootTestGenerationError as exc:
            counters["failed"] += 1
            _update_entry_status(entry_id, "failed", stamp=True)
            context.log(f"Impossible de générer le lien de test : {exc}")
            _update_schedule_report(
                date,
                entry,
                "failed",
                message="Lien du test introuvable ou non générable.",
            )
            counters["processed"] += 1
            context.update_counters(**counters, date=date)
            continue
        except ValueError as exc:
            counters["failed"] += 1
            _update_entry_status(entry_id, "failed", stamp=True)
            context.log(str(exc))
            _update_schedule_report(
                date,
                entry,
                "failed",
                message=str(exc),
            )
            counters["processed"] += 1
            context.update_counters(**counters, date=date)
            continue

        entry["link"] = link
        if generated_link:
            _persist_generated_link(entry, link)
            context.log(f"Lien de test généré automatiquement : {link}")
        elif link_mode == "slug":
            _persist_generated_link(entry, link)
            context.log(f"Lien slug appliqué automatiquement : {link}")
        elif link_mode == "homepage":
            _persist_generated_link(entry, link)
            context.log("Lien homepage appliqué automatiquement pour carousel.")

        display_link = link or "Lien non fourni"
        context.log(f"Lien/source : {display_link}")

        _update_entry_status(entry_id, "running", stamp=True)
        channel_results: Dict[str, Dict[str, object]] = {}
        try:
            if "video" in channels:
                result = run_scheduled_video_publication(
                    certification_id=cert_id,
                    landing=link,
                    content=str(entry_id) if entry_id else None,
                )
            elif "carousel" in channels:
                carousel_topic_id = entry.get("carouselTopicId")
                try:
                    carousel_topic_id_int = int(carousel_topic_id)
                except (TypeError, ValueError):
                    raise ValueError("Aucun sujet de carrousel valide n'est associé à cette planification.")
                result = run_scheduled_carousel_publication(
                    provider_id=provider_id,
                    certification_id=cert_id,
                    exam_url=link,
                    topic_id=carousel_topic_id_int,
                    attach_image=attach_image,
                    content=str(entry_id) if entry_id else None,
                )
            else:
                result = run_scheduled_publication(
                    provider_id=provider_id,
                    certification_id=cert_id,
                    exam_url=link,
                    topic_type=str(entry.get("subject") or ""),
                    channels=channels,
                    attach_image=attach_image,
                    # The schedule entry id is the campaign's finest grain: it
                    # ties a lead back to one specific planned publication.
                    content=str(entry_id) if entry_id else None,
                )
        except Exception as exc:  # pragma: no cover - surfaced in job log
            counters["failed"] += 1
            _update_entry_status(entry_id, "failed", stamp=True)
            context.log(f"Erreur lors du déclenchement des publications : {exc}")
            _update_schedule_report(
                date,
                entry,
                "failed",
                message=f"Erreur lors du déclenchement des publications : {exc}",
                channel_results=channel_results,
                summary="Échec global : publication non déclenchée.",
            )
        else:
            channel_outcomes: List[bool] = []

            if "article" in channels:
                article_payload = result.get("article")
                article_error = result.get("article_error")
                if article_payload:
                    blog_id = result.get("blog_id")
                    context.log(
                        f"Article généré et enregistré"
                        f"{f' (blog #{blog_id})' if blog_id else ''}."
                    )
                    title = result.get("title") or "Article généré"
                    context.log(f"Titre : {_shorten(str(title), limit=120)}")
                    summary_text = result.get("summary") or ""
                    if summary_text:
                        context.log(f"Résumé : {_shorten(str(summary_text), limit=200)}")
                    channel_outcomes.append(True)
                    channel_results["article"] = {"status": "succeeded", "message": title}
                    if result.get("course_art") is not None:
                        context.log("Fiche certification enregistrée.")
                    if result.get("course_art_error"):
                        context.log(f"Fiche certification non enregistrée : {result['course_art_error']}")
                else:
                    channel_outcomes.append(False)
                    message = f"Article non généré : {article_error or 'raison inconnue'}"
                    channel_results["article"] = {"status": "failed", "message": message}
                    context.log(message)

            if "x" in channels:
                tweet_result: SocialPostResult | None = result.get("tweet_result")
                tweet_text = (tweet_result.text if tweet_result else None) or result.get("tweet") or ""
                if tweet_result and tweet_result.published:
                    channel_outcomes.append(True)
                    channel_results["x"] = {"status": "succeeded", "message": _shorten(str(tweet_text))}
                    if tweet_text:
                        context.log(f"Tweet envoyé : {_shorten(str(tweet_text))}")
                    else:
                        context.log("Tweet publié avec succès.")
                else:
                    channel_outcomes.append(False)
                    error = (tweet_result and tweet_result.error) or "Tweet non publié."
                    channel_results["x"] = {"status": "failed", "message": error}
                    context.log(error)
                    if tweet_text:
                        context.log(f"Contenu du tweet : {_shorten(str(tweet_text))}")

            if "linkedin" in channels:
                linkedin_result: SocialPostResult | None = result.get("linkedin_result")
                linkedin_text = (
                    linkedin_result.text if linkedin_result else None
                ) or result.get("linkedin_post") or ""
                if linkedin_result and linkedin_result.published:
                    channel_outcomes.append(True)
                    channel_results["linkedin"] = {
                        "status": "succeeded",
                        "message": _shorten(str(linkedin_text)),
                    }
                    if linkedin_text:
                        context.log(f"Post LinkedIn envoyé : {_shorten(str(linkedin_text))}")
                    else:
                        context.log("Post LinkedIn publié avec succès.")
                else:
                    channel_outcomes.append(False)
                    error = (linkedin_result and linkedin_result.error) or "LinkedIn non publié."
                    channel_results["linkedin"] = {"status": "failed", "message": error}
                    context.log(error)
                    if linkedin_text:
                        context.log(f"Contenu LinkedIn : {_shorten(str(linkedin_text))}")

            if "carousel" in channels:
                carousel_linkedin_result: SocialPostResult | None = result.get("linkedin_result")
                carousel_post = (carousel_linkedin_result.text if carousel_linkedin_result else None) or result.get("linkedin_post") or ""
                carousel_pdf_url = result.get("pdf_url") or ""
                if carousel_linkedin_result and carousel_linkedin_result.published:
                    channel_outcomes.append(True)
                    details = _shorten(str(carousel_post))
                    if carousel_pdf_url:
                        details = f"{details} · PDF: {carousel_pdf_url}" if details else f"PDF: {carousel_pdf_url}"
                    channel_results["carousel"] = {"status": "succeeded", "message": details}
                    context.log("Carousel généré et publication LinkedIn envoyée.")
                    if carousel_pdf_url:
                        context.log(f"PDF du carousel : {carousel_pdf_url}")
                else:
                    channel_outcomes.append(False)
                    error = (carousel_linkedin_result and carousel_linkedin_result.error) or "Carousel LinkedIn non publié."
                    channel_results["carousel"] = {"status": "failed", "message": error}
                    context.log(error)

            if "video" in channels:
                counts = result.get("publication") or {}
                waiting = int(counts.get("needs_token", 0)) + int(counts.get("failed", 0))
                manual = int(counts.get("manual", 0))
                published = int(counts.get("published", 0))

                if waiting:
                    # Not an outright failure: the clips exist and are queued.
                    # The admin has been emailed and can finish from the console.
                    channel_outcomes.append(False)
                    message = f"{waiting} publication(s) en attente d'une action admin (jeton ou échec)."
                    channel_results["video"] = {"status": "failed", "message": message}
                    context.log(message)
                else:
                    channel_outcomes.append(True)
                    message = f"{published} publiée(s) automatiquement, {manual} à publier à la main."
                    channel_results["video"] = {"status": "succeeded", "message": message}
                    context.log(f"Clips générés : {', '.join(result.get('files') or [])}")
                    context.log(message)

            success_count = sum(1 for outcome in channel_outcomes if outcome)
            total_channels = len(channel_outcomes)
            summary_parts = []
            for channel_name, result_data in channel_results.items():
                label = {
                    "article": "Article", "linkedin": "LinkedIn", "x": "X",
                    "carousel": "Carousel", "video": "Vidéo",
                }.get(channel_name, channel_name)
                status_label = "OK" if result_data.get("status") == "succeeded" else "KO"
                message = result_data.get("message")
                summary_parts.append(f"{label}: {status_label}{f' ({message})' if message else ''}")
            summary_text = " · ".join(summary_parts) if summary_parts else None

            if total_channels and success_count == total_channels:
                counters["succeeded"] += 1
                _update_entry_status(entry_id, "succeeded", stamp=True)
                _update_schedule_report(
                    date,
                    entry,
                    "succeeded",
                    message="Publication envoyée sur tous les canaux sélectionnés.",
                    channel_results=channel_results,
                    summary=summary_text,
                )
            elif success_count > 0:
                counters["partial"] += 1
                _update_entry_status(entry_id, "partial", stamp=True)
                _update_schedule_report(
                    date,
                    entry,
                    "partial",
                    message="Publication partielle : au moins un canal a échoué.",
                    channel_results=channel_results,
                    summary=summary_text,
                )
            else:
                counters["failed"] += 1
                _update_entry_status(entry_id, "failed", stamp=True)
                _update_schedule_report(
                    date,
                    entry,
                    "failed",
                    message="Échec sur tous les canaux, voir logs du job.",
                    channel_results=channel_results,
                    summary=summary_text,
                )

        counters["processed"] += 1
        context.update_counters(**counters, date=date)

    context.log(
        f"Planification terminée : {counters['processed']} action(s) traitée(s), "
        f"{counters['succeeded']} réussie(s), {counters['failed']} en échec, "
        f"{counters['partial']} partielle(s)."
    )
    overall_status = "failed" if counters.get("failed") else "partial" if counters.get("partial") else "succeeded"
    _finalise_schedule_report(date, overall_status, counters)
    return counters


@celery_app.task(bind=True, name="schedule.execute")
def execute_schedule_job(self, date: str, entries: List[dict]) -> None:
    """Celery wrapper that processes scheduled actions."""

    job_id = self.request.id
    context = JobContext(job_store, job_id)

    set_cached_status(job_id, "running")
    initialise_job(
        job_store,
        job_id=job_id,
        description="execute-planning",
        metadata={"date": date, "count": len(entries), "entry_ids": [entry.get("id") for entry in entries]},
    )
    job_store.set_status(job_id, "running")

    try:
        counters = _execute_planned_actions(context, date, entries)
    except Exception as exc:  # pragma: no cover - surfaced to caller
        context.set_status("failed", error=str(exc))
        raise
    else:
        if counters.get("failed"):
            context.set_status(
                "failed",
                error="Certaines actions planifiées ont échoué.",
            )
        else:
            context.set_status("completed")


@celery_app.task(name="schedule.dispatch_due")
def dispatch_due_schedules() -> Dict[str, object]:
    """Scan planned publications and enqueue those that are due."""

    now = datetime.now()
    try:
        entries = db.get_schedule_entries()
    except Exception as exc:  # pragma: no cover - defensive path
        app.logger.exception("Impossible de charger les planifications à exécuter automatiquement.")
        raise

    due_by_day: Dict[str, List[dict]] = {}
    skipped_invalid: List[str] = []
    for entry in entries:
        status = _normalise_schedule_status(entry.get("status"))
        if status in {"succeeded", "failed", "partial", "running"}:
            continue
        scheduled_at = _schedule_entry_datetime(entry)
        if scheduled_at is None:
            skipped_invalid.append(str(entry.get("id", "?")))
            continue
        if scheduled_at <= now:
            due_by_day.setdefault(entry["day"], []).append(entry)

    dispatched: List[Dict[str, object]] = []
    for day, day_entries in sorted(due_by_day.items()):
        dispatch = _enqueue_schedule_job(day, day_entries)
        dispatch["date"] = day
        dispatch["count"] = len(day_entries)
        dispatched.append(dispatch)
        entry_ids = [entry.get("id") for entry in day_entries if entry.get("id")]
        if entry_ids:
            try:
                db.update_schedule_status(entry_ids, "queued")
            except Exception as exc:  # pragma: no cover - defensive logging only
                app.logger.exception(
                    "Impossible de marquer les planifications %s comme en file d'attente.",
                    entry_ids,
                )

    summary: Dict[str, object] = {
        "dispatched_batches": len(dispatched),
        "dispatched_entries": sum(item["count"] for item in dispatched) if dispatched else 0,
    }
    if skipped_invalid:
        summary["skipped_invalid"] = skipped_invalid
    return summary


def _is_authenticated() -> bool:
    """Return True when the user is logged in."""

    return session.get("user") == "exboot"


def _session_expired(last_activity: float | None) -> bool:
    """Return True when the session has been idle longer than the allowed duration."""

    if last_activity is None:
        return False
    inactivity_seconds = SESSION_INACTIVITY_MINUTES * 60
    return time.time() - last_activity > inactivity_seconds


def _safe_next_url(target: str | None) -> str | None:
    """Return a safe redirect target or None if it is unsafe."""

    if not target:
        return None
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return None
    if target.startswith("//"):
        return None
    return target


def _current_relative_url() -> str:
    """Return the current request URL as a relative path with query string."""

    full_path = request.full_path or request.path
    if full_path.endswith("?"):
        return full_path[:-1]
    return full_path


@app.before_request
def require_login():
    """Protect the application with a simple session-based login check."""

    allowed_endpoints = {"login", "static", "webhook_receiver"}
    if request.endpoint in allowed_endpoints or request.endpoint is None:
        return None

    if "/api/mcp/" in request.path:
        if _mcp_token_valid():
            return None
        if _is_authenticated():
            if _session_expired(session.get("last_activity")):
                session.clear()
                return jsonify({"status": "error", "message": "Session expirée"}), 401
            session.permanent = True
            session["last_activity"] = time.time()
            return None
        return jsonify({"status": "error", "message": "Authentification MCP requise"}), 401

    if _is_authenticated():
        if _session_expired(session.get("last_activity")):
            session.clear()
            login_url = url_for("login", next=_current_relative_url())
            return redirect(login_url)
        session.permanent = True
        session["last_activity"] = time.time()
        return None

    login_url = url_for("login", next=_current_relative_url())
    return redirect(login_url)


@app.route("/login", methods=["GET", "POST"])
def login():
    error: str | None = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if username == "exboot" and password == GUI_PASSWORD:
            session["user"] = "exboot"
            session["last_activity"] = time.time()
            session.permanent = True
            target = _safe_next_url(request.args.get("next")) or url_for("home")
            return redirect(target)
        error = "Nom d'utilisateur ou mot de passe incorrect."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/schedule/execute", methods=["POST"])
def schedule_execute():
    """Trigger the execution of planned actions for a given day."""

    payload = request.get_json() or {}
    date = (payload.get("date") or "").strip() or "date-inconnue"
    entries = payload.get("entries") or []

    if not isinstance(entries, list) or not entries:
        return jsonify({"error": "Aucune action planifiée transmise."}), 400

    return jsonify(_enqueue_schedule_job(date, entries))


@app.route("/api/mcp/schedule", methods=["POST"])
def mcp_schedule_execute():
    """Trigger planned actions via MCP."""

    payload = request.get_json(silent=True) or {}
    date = (payload.get("date") or "").strip() or "date-inconnue"
    entries = payload.get("entries") or []
    if not isinstance(entries, list) or not entries:
        return jsonify({"error": "Aucune action planifiée transmise."}), 400
    return jsonify(_enqueue_schedule_job(date, entries))


@app.route("/api/mcp/schedule/status/<job_id>", methods=["GET"])
def mcp_schedule_status(job_id: str):
    """Return status for a scheduled MCP job."""

    return schedule_status(job_id)


@app.route("/growth")
def growth():
    """What each acquisition channel actually produced, down to the revenue."""

    days = request.args.get("days", type=int) or 30
    if days not in (7, 30, 90, 365):
        days = 30

    attribution_ready = db.attribution_available()

    totals = db.get_funnel_totals(days)
    channels = db.get_funnel_by_channel(days) if attribution_ready else []
    certifications = db.get_top_certifications_by_leads(days)

    for row in channels:
        row["revenue"] = float(row.get("revenue") or 0)
        for key in ("leads", "opt_ins", "signups", "customers"):
            row[key] = int(row.get(key) or 0)

    def rate(numerator: float, denominator: float) -> float:
        return round(100 * numerator / denominator, 1) if denominator else 0.0

    rates = {
        "lead_to_signup": rate(totals["signups"], totals["leads"]),
        "signup_to_customer": rate(totals["customers"], totals["signups"]),
        "goal": rate(totals["active_recurring"], MONTHLY_REVENUE_GOAL),
    }

    return render_template(
        "growth.html",
        days=days,
        totals=totals,
        rates=rates,
        channels=channels,
        certifications=certifications,
        attribution_ready=attribution_ready,
    )


#: Generated clips live beside the carousels the console already produces.
VIDEO_DIR = Path(__file__).resolve().parent / "uploads" / "videos"


@app.route("/videos")
def videos():
    """The quiz video factory: one question, one clip, one tagged link."""

    clips = []
    if VIDEO_DIR.exists():
        clips = sorted(
            (path.name for path in VIDEO_DIR.glob("*.mp4")),
            reverse=True,
        )[:20]

    published = []
    if db.magnets_available():
        published = [row for row in db.get_magnets() if row.get("pub")]

    queue = []
    summary = {}
    queue_ready = db.video_publications_available()
    if queue_ready:
        queue = db.get_video_publications()
        summary = db.get_video_publication_summary()

    return render_template(
        "videos.html",
        certifications=db.get_public_certifications(),
        magnets=published,
        clips=clips,
        queue=queue,
        queue_ready=queue_ready,
        summary=summary,
        auto_channels=VIDEO_AUTO_CHANNELS,
        channels=videopub.CHANNELS,
        needs_attention=[
            row for row in queue if row["status"] in (videopub.STATUS_NEEDS_TOKEN, videopub.STATUS_FAILED)
        ],
        storyboard=session.pop("video_storyboard", None),
        notice=request.args.get("ok", ""),
        error=request.args.get("error", ""),
    )


@app.route("/videos/queue/<int:publication_id>/retry", methods=["POST"])
def videos_retry(publication_id: int):
    """Put a publication back in the queue and try it straight away.

    This is the button the admin presses after renewing a token: the attempt
    counter is cleared, so a fixed credential gets a full run rather than the
    tail of an exhausted budget.
    """

    db.requeue_video_publication(publication_id)
    dispatch_pending_videos()

    publication = db.get_video_publication(publication_id) or {}
    status = publication.get("status", "")

    if status == videopub.STATUS_PUBLISHED:
        return redirect(url_for("videos", ok="Publié."))
    if status == videopub.STATUS_NEEDS_TOKEN:
        return redirect(url_for("videos", error="Le jeton est toujours refusé : reconnectez le compte."))

    return redirect(url_for("videos", ok="Remis en file."))


@app.route("/videos/queue/<int:publication_id>/published", methods=["POST"])
def videos_mark_published(publication_id: int):
    """Record a clip the admin posted by hand."""

    db.mark_video_published(publication_id, (request.form.get("url") or "").strip())

    return redirect(url_for("videos", ok="Marqué comme publié."))


@app.route("/videos/generate", methods=["POST"])
def videos_generate():
    """Draw a clip from a question of the licensed catalogue."""

    certification_id = request.form.get("certification_id", type=int)
    channels = [
        channel for channel in request.form.getlist("channels") if channel in videopub.CHANNELS
    ] or ["shorts"]

    question = db.get_video_question(certification_id)
    if not question:
        return redirect(
            url_for("videos", error="Aucune question ne convient à une vidéo pour cette certification.")
        )

    # The clip ends on the gated guide when there is one: a view that never
    # reaches the platform earns nothing.
    slug = (request.form.get("magnet") or "").strip()
    landing = f"{EXAMBOOT_BASE_URL}/guide/{slug}" if slug else EXAMBOOT_BASE_URL

    try:
        built = _build_clips_for_channels(question, channels, landing)
    except QuizVideoError as exc:
        return redirect(url_for("videos", error=str(exc)))

    session["video_storyboard"] = [
        {"kind": frame.kind, "duration": frame.duration, "title": frame.title}
        for frame in built["storyboard"]
    ]

    # Publish now rather than waiting for the next beat: the admin is here, and
    # a token problem is worth seeing while they still have the page open.
    if built["queued"]:
        dispatch_pending_videos()

    return redirect(
        url_for("videos", ok=f"{len(built['files'])} clip(s) · {built['duration']} s")
    )


def _build_clips_for_channels(
    question: dict,
    channels: List[str],
    landing: str,
    content: Optional[str] = None,
) -> Dict[str, object]:
    """One clip per feed, each ending on its own tagged link.

    The link is drawn into the last frame, so a per-feed tag means a per-feed
    render. Rendering costs seconds; knowing which feed produced an address is
    the entire point of the exercise.
    """

    caption = build_caption(question, landing)
    files: List[str] = []
    storyboard = []
    duration = 0.0
    queued = False

    for channel in channels:
        cta = video_link(landing, channel=channel, content=content or str(question["id"]))
        name = f"quiz-{question['cert_id']}-{question['id']}-{channel}.mp4"
        clip = build_quiz_video(question, VIDEO_DIR / name, cta_url=cta)

        files.append(name)
        storyboard = clip["storyboard"]
        duration = clip["duration"]

        if db.video_publications_available():
            db.queue_video_publication(
                file=name,
                channel=channel,
                caption=f"{caption}\n\n{cta}",
                link=cta,
                question=question["id"],
                course=question["cert_id"],
                status="pending" if channel in VIDEO_AUTO_CHANNELS else videopub.STATUS_MANUAL,
            )
            queued = True

    return {"files": files, "storyboard": storyboard, "duration": duration, "queued": queued}


@app.route("/videos/<path:filename>")
def videos_download(filename: str):
    """Serve one generated clip for upload to the short-form feeds."""

    try:
        resolved = (VIDEO_DIR / filename).resolve()
        resolved.relative_to(VIDEO_DIR.resolve())
    except (ValueError, RuntimeError):
        return jsonify({"error": "Chemin de fichier invalide."}), 400

    if resolved.suffix.lower() != ".mp4" or not resolved.is_file():
        return jsonify({"error": "Fichier introuvable."}), 404

    return send_from_directory(resolved.parent, resolved.name, as_attachment=True)


@app.route("/magnets")
def magnets():
    """Which gated asset earns addresses, and which one only gets read."""

    if not db.magnets_available():
        return render_template(
            "magnets.html",
            magnets_ready=False,
            magnets=[],
            totals={},
            notice=request.args.get("ok", ""),
            error=request.args.get("error", ""),
        )

    rows = db.get_magnets()
    for row in rows:
        views = int(row.get("views") or 0)
        row["rate"] = round(100 * int(row.get("captures") or 0) / views, 1) if views else 0.0
        row["url"] = f"{EXAMBOOT_BASE_URL}/guide/{row['slug']}"

    return render_template(
        "magnets.html",
        magnets_ready=True,
        magnets=rows,
        totals=db.get_magnet_totals(),
        notice=request.args.get("ok", ""),
        error=request.args.get("error", ""),
    )


@app.route("/magnets/<int:magnet_id>/publish", methods=["POST"])
def magnets_publish(magnet_id: int):
    """Take one asset online or offline."""

    published = request.form.get("pub") == "1"
    db.set_magnet_published(magnet_id, published)

    return redirect(url_for("magnets", ok="En ligne." if published else "Retiré."))


@app.route("/prospects")
def prospects():
    """The trainer pipeline: who was sourced, who got the gift, who signed."""

    if not db.prospects_available():
        return render_template(
            "prospects.html",
            pipeline_ready=False,
            prospects=[],
            funnel={},
            statuses=db.PROSPECT_STATUSES,
            certifications=[],
            selected=None,
            messages=[],
            status_filter="",
            notice=request.args.get("ok", ""),
            error=request.args.get("error", ""),
        )

    status_filter = request.args.get("status", "").strip()
    if status_filter not in db.PROSPECT_STATUSES:
        status_filter = ""

    rows = db.get_prospects(status_filter or None)
    for row in rows:
        row["follow_up"] = next_follow_up(row)

    selected_id = request.args.get("prospect", type=int)
    selected = next((row for row in rows if row["id"] == selected_id), None)
    if selected is None and selected_id:
        selected = db.get_prospect(selected_id)

    return render_template(
        "prospects.html",
        pipeline_ready=True,
        prospects=rows,
        funnel=db.get_prospect_funnel(),
        statuses=db.PROSPECT_STATUSES,
        certifications=db.get_public_certifications(),
        selected=selected,
        messages=build_messages(selected) if selected else [],
        status_filter=status_filter,
        notice=request.args.get("ok", ""),
        error=request.args.get("error", ""),
    )


@app.route("/prospects/add", methods=["POST"])
def prospects_add():
    """Source one trainer into the pipeline."""

    name = (request.form.get("name") or "").strip()
    if not name:
        return redirect(url_for("prospects", error="Le nom est obligatoire."))

    db.insert_prospect(
        name=name,
        email=(request.form.get("email") or "").strip() or None,
        organisation=(request.form.get("organisation") or "").strip() or None,
        profile_url=(request.form.get("profile_url") or "").strip() or None,
        source=(request.form.get("source") or "manual").strip() or "manual",
        course=request.form.get("course", type=int),
        notes=(request.form.get("notes") or "").strip() or None,
    )

    return redirect(url_for("prospects", ok=f"{name} ajouté au pipeline."))


@app.route("/prospects/<int:prospect_id>/gift", methods=["POST"])
def prospects_gift(prospect_id: int):
    """Generate the personalised test and tag it back to this prospect."""

    prospect = db.get_prospect(prospect_id)
    if not prospect:
        return redirect(url_for("prospects", error="Prospect introuvable."))

    certification_id = prospect.get("course")
    if not certification_id:
        return redirect(
            url_for("prospects", error="Choisissez d'abord la certification que ce formateur enseigne.")
        )

    try:
        url, _ = ensure_exam_url(int(certification_id), "")
    except ExambootTestGenerationError as exc:
        return redirect(url_for("prospects", error=str(exc)))

    tagged = gift_link(url, prospect_id)
    db.record_prospect_gift(prospect_id, tagged)

    return redirect(url_for("prospects", prospect=prospect_id, ok="Test cadeau généré."))


@app.route("/prospects/<int:prospect_id>/follow-up", methods=["POST"])
def prospects_follow_up(prospect_id: int):
    """Log that the next message of the sequence has been sent."""

    db.record_prospect_follow_up(prospect_id)

    return redirect(url_for("prospects", prospect=prospect_id, ok="Relance enregistrée."))


@app.route("/prospects/<int:prospect_id>/status", methods=["POST"])
def prospects_status(prospect_id: int):
    """Move a prospect along the pipeline by hand."""

    try:
        db.update_prospect_status(prospect_id, (request.form.get("status") or "").strip())
    except ValueError as exc:
        return redirect(url_for("prospects", error=str(exc)))

    return redirect(url_for("prospects", ok="Statut mis à jour."))


@app.route("/prospects/sync", methods=["POST"])
def prospects_sync():
    """Reconcile the pipeline with the accounts and orders on the platform."""

    linked = db.match_prospects_to_accounts()

    return redirect(url_for("prospects", ok=f"{linked} prospect(s) rattaché(s) à un compte."))


@app.route("/reports")
def reports():
    providers = [{"id": row[0], "name": row[1]} for row in db.get_providers()]
    provider_id = request.args.get("provider_id", type=int)
    certifications = []
    provider_cert_ids = set()
    if provider_id:
        certifications = [
            {"id": row[0], "name": row[1]}
            for row in db.get_certifications_by_provider(provider_id)
        ]
        provider_cert_ids = {item["id"] for item in certifications}
    certification_id = request.args.get("cert_id", type=int)
    if certification_id and provider_cert_ids and certification_id not in provider_cert_ids:
        certification_id = None

    futures = {
        "domain_counts": db.execute_async(
            db.get_domain_question_counts_for_cert, certification_id
        )
        if certification_id
        else None,
        "missing_correct": db.execute_async(db.get_certifications_missing_correct_answers),
        "missing_correct_domains": db.execute_async(
            db.get_domains_missing_correct_answers, certification_id
        )
        if certification_id
        else None,
        "missing_answers": db.execute_async(db.get_domains_missing_answers_by_type),
        "missing_domains": db.execute_async(db.get_certifications_without_domains),
        "question_activity": db.execute_async(db.get_question_activity_by_day, 30),
        "unpublished_report": db.execute_async(db.get_unpublished_certifications_report, True),
    }

    domain_counts = futures["domain_counts"].result() if futures["domain_counts"] else []
    missing_correct = futures["missing_correct"].result()
    missing_correct_domains = (
        futures["missing_correct_domains"].result()
        if futures["missing_correct_domains"]
        else []
    )
    missing_answers = futures["missing_answers"].result()
    missing_domains = futures["missing_domains"].result()
    question_activity_rows = futures["question_activity"].result()
    unpublished_rows = futures["unpublished_report"].result()

    today = datetime.now().date()
    last_days = [today - timedelta(days=offset) for offset in range(0, 30)]
    activity_by_day = {day.isoformat(): [] for day in last_days}

    for row in question_activity_rows:
        if certification_id and row.get("certification_id") != certification_id:
            continue
        if provider_cert_ids and row.get("certification_id") not in provider_cert_ids:
            continue
        raw_day = row.get("day")
        if isinstance(raw_day, (datetime, date)):
            day_key = raw_day.date().isoformat() if isinstance(raw_day, datetime) else raw_day.isoformat()
        else:
            day_key = str(raw_day)
        if day_key not in activity_by_day:
            continue
        activity_by_day[day_key].append(row)

    question_activity = []
    for day in last_days:
        day_key = day.isoformat()
        day_rows = sorted(
            activity_by_day.get(day_key, []),
            key=lambda item: (item.get("certification_name") or "").lower(),
        )
        question_activity.append(
            {
                "day": day.strftime("%d/%m/%Y"),
                "certifications": day_rows,
            }
        )

    unpublished_by_provider = {}
    for row in unpublished_rows:
        if provider_id and row["provider_id"] != provider_id:
            continue
        if certification_id and row["cert_id"] != certification_id:
            continue
        provider_key = row["provider_id"]
        provider_entry = unpublished_by_provider.setdefault(
            provider_key,
            {
                "provider_id": row["provider_id"],
                "provider_name": row["provider_name"],
                "certifications": [],
            },
        )
        provider_entry["certifications"].append(
            {
                "id": row["cert_id"],
                "name": row["cert_name"],
                "total_questions": row["total_questions"],
                "default_questions": row["default_questions"],
                "default_module_id": row["default_module_id"],
                "default_cert_id": row.get("default_cert_id"),
                "default_provider_id": row.get("default_provider_id"),
            }
        )

    unpublished_providers = sorted(
        unpublished_by_provider.values(),
        key=lambda item: (item["provider_name"] or "").lower(),
    )
    for provider in unpublished_providers:
        provider["certifications"].sort(key=lambda item: (item["name"] or "").lower())

    if provider_cert_ids:
        missing_correct = [
            item for item in missing_correct if item.get("id") in provider_cert_ids
        ]
        missing_domains = [
            item for item in missing_domains if item.get("id") in provider_cert_ids
        ]
        missing_answers = [
            item
            for item in missing_answers
            if item.get("certification_id") in provider_cert_ids
        ]
    if certification_id:
        missing_correct = [
            item for item in missing_correct if item.get("id") == certification_id
        ]
        missing_domains = [
            item for item in missing_domains if item.get("id") == certification_id
        ]
        missing_answers = [
            item
            for item in missing_answers
            if item.get("certification_id") == certification_id
        ]

    certification_label = "—"
    if certification_id:
        match = next(
            (item for item in certifications if item["id"] == certification_id), None
        )
        certification_label = match["name"] if match else str(certification_id)

    return render_template(
        "reports.html",
        certification_id=certification_id,
        certification_label=certification_label,
        providers=providers,
        certifications=certifications,
        selected_provider_id=provider_id,
        selected_cert_id=certification_id,
        domain_counts=domain_counts,
        missing_correct=missing_correct,
        missing_correct_domains=missing_correct_domains,
        missing_answers=missing_answers,
        missing_domains=missing_domains,
        question_activity=question_activity,
        unpublished_providers=unpublished_providers,
    )


@app.route("/reports/api/certifications/<int:provider_id>")
def reports_certifications(provider_id: int):
    certifications = db.get_certifications_by_provider(provider_id)
    return jsonify(
        [{"id": row[0], "name": row[1]} for row in certifications]
    )


@app.route("/stats/files")
def stats_files():
    search_query = (request.args.get("q") or "").strip()
    rows = db.get_pdf_import_history(search=search_query or None, limit=1000)
    return render_template("stats_files.html", rows=rows, search_query=search_query)


@app.route("/stats/files/delete", methods=["POST"])
def stats_files_delete():
    row_id = request.form.get("row_id", type=int)
    search_query = (request.form.get("q") or "").strip()
    if row_id is not None:
        db.delete_pdf_import_history_row(row_id)
    return redirect(url_for("stats_files", q=search_query))


@app.route("/stats/webhook")
def stats_webhook():
    events = _load_webhook_buffer()
    if not events:
        try:
            events = db.get_webhook_events(limit=50)
        except Exception as exc:  # pragma: no cover - runtime path
            app.logger.warning("Lecture webhook DB impossible: %s", exc)
    return render_template("webhook.html", events=events)


@app.route("/stats/webhook/events")
def stats_webhook_events():
    after_id = request.args.get("after", type=int) or 0
    events = _load_webhook_buffer(after_id=after_id)
    if not events:
        try:
            events = db.get_webhook_events(after_id=after_id, limit=WEBHOOK_EVENT_LIMIT)
        except Exception as exc:  # pragma: no cover - runtime path
            app.logger.warning("Lecture webhook DB impossible: %s", exc)
            events = []
    return jsonify({"events": events})


@app.route("/webhook", methods=["POST"])
def webhook_receiver():
    global WEBHOOK_EVENT_COUNTER
    secret = os.getenv("EXAMBOOT_WEBHOOK_SECRET")
    if not secret:
        app.logger.error("Secret webhook manquant: EXAMBOOT_WEBHOOK_SECRET")
        return jsonify({"status": "error", "error": "missing webhook secret"}), 500

    raw_body = request.get_data()
    signature_header = request.headers.get("X-Webhook-Signature", "")
    signature_value = signature_header.split("=", 1)[-1].strip()
    expected_signature = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not signature_value or not hmac.compare_digest(signature_value, expected_signature):
        return jsonify({"status": "error", "error": "invalid signature"}), 401

    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"status": "error", "error": "invalid json"}), 400

    header_event_id = request.headers.get("X-Webhook-Event-Id")
    header_sent_at = request.headers.get("X-Webhook-Sent-At")
    payload_event_id = data.get("event_id") if isinstance(data, dict) else None

    if not header_event_id or not header_sent_at or not payload_event_id:
        return (
            jsonify({"status": "error", "error": "missing webhook id or sent_at"}),
            400,
        )
    if str(payload_event_id) != str(header_event_id):
        return (
            jsonify({"status": "error", "error": "event_id mismatch"}),
            400,
        )

    received_at = datetime.utcnow()
    source_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    headers = dict(request.headers)

    payload: Dict[str, object] = {
        "received_at": received_at.isoformat() + "Z",
        "source_ip": source_ip,
        "event_id": header_event_id,
        "sent_at": header_sent_at,
        "data": data,
    }

    event_id: int | None = None
    try:
        existing_event_id = db.get_webhook_event_by_event_id(str(header_event_id))
        if existing_event_id is not None:
            return jsonify({"status": "duplicate", "id": existing_event_id}), 200
        event_id = db.insert_webhook_event(
            received_at,
            source_ip,
            data,
            event_id=str(header_event_id),
            headers=headers,
        )
    except Exception as exc:  # pragma: no cover - runtime path
        app.logger.warning("Insertion webhook DB impossible: %s", exc)
        return jsonify({"status": "error", "error": "storage failure"}), 500

    if event_id is None:
        with WEBHOOK_EVENT_LOCK:
            WEBHOOK_EVENT_COUNTER += 1
            event_id = WEBHOOK_EVENT_COUNTER

    payload["id"] = event_id
    _push_webhook_buffer(payload)

    return jsonify({"status": "ok"})


@app.route("/mcp")
def mcp_monitoring():
    return render_template("mcp.html")


@app.route("/mcp/client")
def mcp_client():
    return render_template("mcp_client.html")


@app.route("/planner")
def planner():
    return render_template("planner.html")


@app.route("/certification")
def certification():
    return render_template("certification.html")


@app.route("/api/certification/providers")
def certification_providers():
    providers = [
        {"id": provider_id, "name": name}
        for provider_id, name in db.get_providers()
    ]
    return jsonify({"providers": providers})


@app.route("/api/certification/certifications/<int:provider_id>")
def certification_certifications(provider_id: int):
    certifications = [
        {"id": cert_id, "name": name, "code": code, "descr2": descr2, "pub": pub}
        for cert_id, name, code, descr2, pub in db.get_certifications_by_provider_with_details(provider_id)
    ]
    return jsonify({"certifications": certifications})


@app.route("/api/certification/certifications", methods=["POST"])
def certification_create():
    payload = request.get_json() or {}
    provider_id = payload.get("provider_id")
    name = (payload.get("name") or "").strip()
    code = (payload.get("code") or "").strip() or None
    descr2 = (payload.get("descr2") or "").strip() or None
    if not provider_id or not name:
        return jsonify({"error": "provider_id et name requis"}), 400
    try:
        new_id = db.create_certification(int(provider_id), name, code, descr2)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({"id": new_id, "name": name, "code": code, "descr2": descr2})


@app.route("/api/certification/certifications/<int:cert_id>", methods=["PUT"])
def certification_update(cert_id: int):
    payload = request.get_json() or {}
    name = (payload.get("name") or "").strip()
    code = (payload.get("code") or "").strip() or None
    descr2 = (payload.get("descr2") or "").strip() or None
    if not name:
        return jsonify({"error": "name requis"}), 400
    try:
        db.update_certification(cert_id, name, code, descr2)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({"id": cert_id, "name": name, "code": code, "descr2": descr2})


@app.route("/api/certification/certifications/<int:cert_id>", methods=["DELETE"])
def certification_delete(cert_id: int):
    try:
        db.delete_certification(cert_id)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({"status": "deleted"})


@app.route("/api/certification/certifications/<int:cert_id>/domains")
def certification_domains(cert_id: int):
    domains = [
        {"id": domain_id, "name": name, "descr": descr, "code_cert": code_cert}
        for domain_id, name, descr, code_cert in db.get_domains_with_details(cert_id)
    ]
    return jsonify({"domains": domains})


@app.route("/api/certification/domains", methods=["POST"])
def certification_domain_create():
    payload = request.get_json() or {}
    cert_id = payload.get("certification_id")
    name = (payload.get("name") or "").strip()
    descr = (payload.get("descr") or "").strip() or None
    code_cert = (payload.get("code_cert") or "").strip() or None
    if not cert_id or not name:
        return jsonify({"error": "certification_id et name requis"}), 400
    try:
        new_id = db.create_domain(int(cert_id), name, descr, code_cert)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({"id": new_id, "name": name, "descr": descr, "code_cert": code_cert})


@app.route("/api/certification/domains/<int:domain_id>", methods=["PUT"])
def certification_domain_update(domain_id: int):
    payload = request.get_json() or {}
    name = (payload.get("name") or "").strip()
    descr = (payload.get("descr") or "").strip() or None
    code_cert = (payload.get("code_cert") or "").strip() or None
    if not name:
        return jsonify({"error": "name requis"}), 400
    try:
        db.update_domain(domain_id, name, descr, code_cert)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({"id": domain_id, "name": name, "descr": descr, "code_cert": code_cert})


@app.route("/api/certification/domains/<int:domain_id>", methods=["DELETE"])
def certification_domain_delete(domain_id: int):
    try:
        db.delete_domain(domain_id)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    return jsonify({"status": "deleted"})


@app.route("/api/mcp/unpublished-certifications")
def mcp_unpublished_certifications():
    """Return unpublished certifications with default domain metrics for MCP."""

    return jsonify(db.get_unpublished_certifications_report())


@app.route("/api/mcp/client/providers")
def mcp_client_providers():
    """Return providers for MCP client selects."""

    providers = [
        {"id": provider_id, "name": name}
        for provider_id, name in db.get_providers()
    ]
    return jsonify({"providers": providers})


@app.route("/api/planner/providers")
def planner_providers():
    """Return providers for planner selects."""

    providers = [
        {"id": provider_id, "name": name}
        for provider_id, name in db.get_providers()
    ]
    return jsonify({"providers": providers})


def _planner_certifications_payload(provider_id: int | None = None):
    if provider_id is None:
        rows = []
        for provider_row in db.get_providers():
            pid = provider_row[0]
            rows.extend(db.get_certifications_by_provider_with_pub(pid))
    else:
        rows = db.get_certifications_by_provider_with_pub(provider_id)
    certifications = [
        {
            "id": cert_id,
            "name": name,
            "code": code,
            "pub": pub,
            "total_questions": int(total_questions or 0),
            "default_module_id": default_module_id,
            "default_cert_id": default_cert_id,
            "default_provider_id": default_provider_id,
        }
        for (
            cert_id,
            name,
            code,
            pub,
            total_questions,
            default_module_id,
            default_cert_id,
            default_provider_id,
        ) in rows
    ]
    return jsonify({"certifications": certifications})


@app.route("/api/planner/certifications")
def planner_certifications_all():
    """Return certifications with pub state across all providers."""

    return _planner_certifications_payload(None)


@app.route("/api/planner/certifications/<int:provider_id>")
def planner_certifications(provider_id: int):
    """Return certifications with pub state for a provider."""

    return _planner_certifications_payload(provider_id)


@app.route("/api/mcp/client/certifications/<int:provider_id>")
def mcp_client_certifications(provider_id: int):
    """Return certifications with codes for MCP client selects."""

    certifications = [
        {"id": cert_id, "name": name, "code": code}
        for cert_id, name, code in db.get_certifications_by_provider_with_code(provider_id)
    ]
    return jsonify({"certifications": certifications})


@app.route("/api/mcp/client/modules/<int:cert_id>")
def mcp_client_modules(cert_id: int):
    """Return modules (domains) for MCP client selects."""

    modules = [
        {"id": module_id, "name": name}
        for module_id, name in db.get_domains_by_certification(cert_id)
    ]
    return jsonify({"modules": modules})


@app.route("/api/mcp/client/certifications/pub", methods=["POST"])
def mcp_client_update_cert_pub():
    """Update certification pub status for MCP client."""

    payload = request.get_json(silent=True) or {}
    cert_id = payload.get("cert_id")
    pub_status = payload.get("pub")
    try:
        cert_id = int(cert_id)
        pub_status = int(pub_status)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "cert_id ou pub invalide"}), 400

    db.update_certification_pub(cert_id, pub_status)
    return jsonify({"status": "ok", "cert_id": cert_id, "pub": pub_status})


@app.route("/api/mcp/client/providers/<int:provider_id>/pub")
def mcp_client_provider_pub(provider_id: int):
    """Return provider-level pub state."""

    data = db.get_provider_pub_status(provider_id)
    return jsonify({"status": "ok", **data})


@app.route("/api/mcp/client/providers/pub", methods=["POST"])
def mcp_client_update_provider_pub():
    """Update pub status for all certifications in a provider."""

    payload = request.get_json(silent=True) or {}
    provider_id = payload.get("provider_id")
    pub_status = payload.get("pub")
    try:
        provider_id = int(provider_id)
        pub_status = int(pub_status)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "provider_id ou pub invalide"}), 400

    updated = db.update_provider_certifications_pub(provider_id, pub_status)
    return jsonify(
        {
            "status": "ok",
            "provider_id": provider_id,
            "pub": pub_status,
            "updated": updated,
        }
    )


@app.route("/populate", methods=["GET", "POST"])
def populate_index():
    if request.method == "POST":
        provider_id = int(request.form.get("provider_id"))
        cert_id = int(request.form.get("cert_id"))
        distribution_override = _normalise_distribution(request.form.get("distribution"))
        apply_addition = _is_truthy(request.form.get("apply_addition"))
        return render_template(
            "populate.html",
            provider_id=provider_id,
            cert_id=cert_id,
            is_populating=True,
            selected_distribution=distribution_override,
            selected_apply_addition=apply_addition,
            distribution_defaults=DISTRIBUTION,
        )
    providers = db.get_providers()
    return render_template(
        "populate.html",
        providers=providers,
        is_populating=False,
        distribution_defaults=DISTRIBUTION,
        selected_apply_addition=False,
    )

@app.route("/populate/get_certifications", methods=["POST"])
def get_certifications():
    provider_id = int(request.form.get("provider_id"))
    certs = db.get_certifications_by_provider(provider_id)
    cert_list = [{"id": cert[0], "name": cert[1]} for cert in certs]
    return jsonify(cert_list)


def _compute_fix_progress(cert_id, action):
    if not cert_id:
        return {"total": 0, "corrected": 0, "remaining": 0}

    if action == "assign":
        total = db.count_questions_with_answers(cert_id)
        remaining = db.count_questions_missing_correct_answer(cert_id)
    elif action == "drag":
        nature_code = db.nature_mapping['drag-n-drop']
        total = db.count_questions_by_nature(cert_id, nature_code)
        remaining = db.count_questions_without_answers_by_nature(cert_id, nature_code)
    elif action == "matching":
        nature_code = db.nature_mapping['matching']
        total = db.count_questions_by_nature(cert_id, nature_code)
        remaining = db.count_questions_without_answers_by_nature(cert_id, nature_code)
    else:
        # action == "auto" : questions sans réponse + questions sans bonne réponse
        missing_answers = db.count_questions_without_answers(cert_id)
        missing_correct = db.count_questions_missing_correct_answer(cert_id)
        remaining = missing_answers + missing_correct
        # total = toutes les questions de la certification
        total_with_answers = db.count_questions_with_answers(cert_id)
        total = total_with_answers + missing_answers

    corrected = max(total - remaining, 0)
    return {"total": total, "corrected": corrected, "remaining": remaining}


@app.route("/fix", methods=["GET"])
def fix_index():
    providers = db.get_providers()

    selected_provider_id = request.args.get("provider_id", type=int)
    selected_cert_id = request.args.get("cert_id", type=int)
    selected_action = request.args.get("action", default="assign") or "assign"

    if selected_provider_id is None and providers:
        selected_provider_id = providers[0][0]

    initial_progress = None
    if selected_cert_id is not None:
        initial_progress = _compute_fix_progress(selected_cert_id, selected_action)

    return render_template(
        "fix.html",
        providers=providers,
        selected_provider_id=selected_provider_id,
        selected_cert_id=selected_cert_id,
        selected_action=selected_action,
        initial_progress=initial_progress,
    )


@app.route("/fix/get_certifications", methods=["POST"])
def fix_get_certifications():
    provider_id = int(request.form.get("provider_id"))
    certs = db.get_certifications_by_provider_with_code(provider_id)
    cert_list = [
        {"id": cert[0], "name": cert[1], "code_cert": cert[2] or ""}
        for cert in certs
    ]
    return jsonify(cert_list)


@app.route("/fix/get_progress", methods=["POST"])
def fix_get_progress():
    cert_id = request.form.get("cert_id", type=int)
    action = request.form.get("action", type=str) or "assign"
    progress = _compute_fix_progress(cert_id, action)
    return jsonify(progress)


@app.route("/edit-code-cert", methods=["GET"])
def edit_code_cert_index():
    providers = db.get_providers()
    return render_template(
        "edit_code_cert.html",
        providers=providers,
    )


def _normalize_code_cert_results(
    results: list[dict],
    cert_name_map: dict[str, int],
) -> dict[int, dict]:
    mapped: dict[int, dict] = {}
    for item in results or []:
        if not isinstance(item, dict):
            continue
        cert_id = item.get("cert_id")
        cert_name = (item.get("cert_name") or "").strip()
        if cert_id is None and cert_name:
            cert_id = cert_name_map.get(cert_name.lower())
        try:
            cert_id = int(cert_id)
        except (TypeError, ValueError):
            continue
        mapped[cert_id] = {
            "code_cert_key": (item.get("code_cert_key") or "").strip(),
            "source_url": (item.get("source_url") or "").strip(),
        }
    return mapped


def run_edit_code_cert(context: JobContext, provider_id: int) -> None:
    """Update code_cert_key values for all certifications in a provider."""

    providers = {pid: name for pid, name in db.get_providers()}
    provider_name = providers.get(provider_id)
    if not provider_name:
        message = f"Provider with id {provider_id} not found."
        context.log(message)
        raise ValueError(message)

    certifications = db.get_certifications_by_provider_with_code(provider_id)
    total = len(certifications)
    context.update_counters(
        total=total,
        processed=0,
        updated=0,
        skipped=0,
        failed=0,
        progress=0,
    )

    if total == 0:
        context.log("Aucune certification trouvée pour ce provider.")
        return

    context.log(
        f"Démarrage de la mise à jour des codes pour {total} certification(s) ({provider_name})."
    )

    batch_size = 20
    processed = 0
    updated = 0
    skipped = 0
    failed = 0

    cert_name_map = {
        (str(cert[1]).strip().lower()): int(cert[0]) for cert in certifications if cert[1]
    }

    for batch_index in range(0, total, batch_size):
        context.wait_if_paused()
        batch = certifications[batch_index : batch_index + batch_size]
        payload = [
            {"cert_id": cert_id, "cert_name": cert_name}
            for cert_id, cert_name, _code in batch
        ]
        context.log(
            f"Recherche des codes pour le lot {batch_index // batch_size + 1}"
            f"/{(total + batch_size - 1) // batch_size} ({len(payload)} certification(s))."
        )
        try:
            results = generate_code_cert_keys(provider_name, payload)
            mapped_results = _normalize_code_cert_results(results, cert_name_map)
        except Exception as exc:
            context.log(f"Erreur OpenAI pour le lot: {exc}")
            failed += len(batch)
            processed += len(batch)
            progress = round((processed / total) * 100, 1) if total else 100
            context.update_counters(
                processed=processed,
                failed=failed,
                progress=progress,
            )
            time.sleep(API_REQUEST_DELAY)
            continue

        for cert_id, cert_name, old_code in batch:
            context.wait_if_paused()
            result = mapped_results.get(cert_id, {})
            new_code = (result.get("code_cert_key") or "").strip()
            source_url = (result.get("source_url") or "").strip()

            if not new_code:
                skipped += 1
                processed += 1
                context.log(
                    f"[{cert_id}] {cert_name}: aucun code trouvé (source officielle introuvable)."
                )
            else:
                try:
                    db.update_certification_code_cert_key(
                        cert_id,
                        new_code,
                        old_code=old_code,
                    )
                    updated += 1
                    processed += 1
                    source_suffix = f" | Source: {source_url}" if source_url else ""
                    context.log(
                        f"[{cert_id}] {cert_name}: code_cert_key mis à jour → {new_code}{source_suffix}"
                    )
                except Exception as exc:  # pragma: no cover - DB errors surfaced in logs
                    failed += 1
                    processed += 1
                    context.log(
                        f"[{cert_id}] {cert_name}: échec mise à jour base → {exc}"
                    )

            progress = round((processed / total) * 100, 1) if total else 100
            context.update_counters(
                processed=processed,
                updated=updated,
                skipped=skipped,
                failed=failed,
                progress=progress,
            )

        time.sleep(API_REQUEST_DELAY)

    context.log(
        f"Mise à jour terminée: {updated} modifiée(s), {skipped} ignorée(s), {failed} échec(s)."
    )


@celery_app.task(bind=True, name="edit_code_cert.run")
def run_edit_code_cert_job(self, provider_id: int) -> None:
    """Celery task wrapper for :func:`run_edit_code_cert`."""

    job_id = self.request.id
    context = JobContext(job_store, job_id)

    set_cached_status(job_id, "running")
    try:
        job_store.set_status(job_id, "running")
    except JobStoreError:
        initialise_job(
            job_store,
            job_id=job_id,
            description="edit-code-cert",
            metadata={"provider_id": provider_id},
        )
        job_store.set_status(job_id, "running")

    try:
        run_edit_code_cert(context, provider_id)
    except Exception as exc:  # pragma: no cover - propagated to Celery
        context.set_status("failed", error=str(exc))
        raise
    else:
        context.set_status("completed")


def _start_edit_code_cert_job_inline(job_id: str, provider_id: int):
    """Launch the code-cert workflow in a local background thread."""

    def _run_inline() -> None:
        context = JobContext(job_store, job_id)
        set_cached_status(job_id, "running")
        try:
            job_store.set_status(job_id, "running")
        except JobStoreError:
            initialise_job(
                job_store,
                job_id=job_id,
                description="edit-code-cert",
                metadata={"provider_id": provider_id},
            )
            job_store.set_status(job_id, "running")

        try:
            run_edit_code_cert(context, provider_id)
        except Exception as inline_exc:  # pragma: no cover - surfaced via job status
            app.logger.exception(
                "Inline code-cert job failed: provider_id=%s", provider_id
            )
            context.set_status("failed", error=str(inline_exc))
        else:
            context.set_status("completed")

    threading.Thread(
        target=_run_inline,
        name=f"edit-code-cert-inline-{job_id}",
        daemon=True,
    ).start()

    return jsonify({"status": "queued", "job_id": job_id, "mode": "inline"})


@app.route("/edit-code-cert/process", methods=["POST"])
def edit_code_cert_process():
    provider_id = request.form.get("provider_id", type=int)

    if provider_id is None:
        return jsonify({"error": "provider_id requis"}), 400

    job_id = initialise_job(
        job_store,
        job_id=uuid.uuid4().hex,
        description="edit-code-cert",
        metadata={"provider_id": provider_id},
    )

    if _is_task_queue_disabled():
        return _start_edit_code_cert_job_inline(job_id, provider_id)

    try:
        run_edit_code_cert_job.apply_async(args=(provider_id,), task_id=job_id)
    except QUEUE_EXCEPTIONS as exc:  # pragma: no cover - defensive, surfaced to client
        app.logger.exception(
            "Unable to enqueue edit-code-cert job: provider_id=%s; falling back to inline execution",
            provider_id,
        )
        _disable_task_queue(str(exc))
        return _start_edit_code_cert_job_inline(job_id, provider_id)
    except Exception as exc:
        if getattr(celery_app.conf, "task_always_eager", False):
            app.logger.exception(
                "Edit code-cert job failed during eager execution: provider_id=%s",
                provider_id,
            )
            try:
                status = job_store.get_status(job_id) or {}
            except JobStoreError:
                status = {}
            payload = {"status": status.get("status", "failed"), "job_id": job_id}
            error = status.get("error") or str(exc)
            if error:
                payload["error"] = error
            return jsonify(payload)
        raise

    return jsonify({"status": "queued", "job_id": job_id})


@app.route("/edit-code-cert/status/<job_id>", methods=["GET"])
def edit_code_cert_status(job_id):
    data, error_response, status = _load_job_status(job_id)
    if error_response is not None:
        return error_response, status
    return jsonify(data)


def run_fix(context: JobContext, provider_id: int, cert_id: int, action: str) -> None:
    """Correct or complete questions for a certification asynchronously."""

    providers = {pid: name for pid, name in db.get_providers()}
    provider_name = providers.get(provider_id)
    if not provider_name:
        message = f"Provider with id {provider_id} not found."
        context.log(message)
        raise ValueError(message)

    certifications = {cid: name for cid, name in db.get_certifications_by_provider(provider_id)}
    cert_name = certifications.get(cert_id)
    if not cert_name:
        message = f"Certification with id {cert_id} not found."
        context.log(message)
        raise ValueError(message)

    action = action or "assign"
    context.log(
        f"Starting fix workflow for provider '{provider_name}', certification '{cert_name}' (action={action})."
    )

    progress = _compute_fix_progress(cert_id, action)
    total = progress.get("total", 0) or 0
    corrected = progress.get("corrected", 0) or 0
    remaining = progress.get("remaining", 0) or 0

    context.update_counters(
        total=total,
        corrected=corrected,
        remaining=remaining,
        processed=0,
        action=action,
    )

    if remaining <= 0:
        context.log("Nothing to process for the selected certification.")
        return

    max_workers = _env_int(
        "FIX_MAX_WORKERS",
        _default_parallelism(maximum=4),
        minimum=1,
        maximum=32,
    )
    if max_workers > 1:
        context.log(f"Exécution en parallèle avec {max_workers} worker(s).")

    counters_lock = Lock()
    state = {
        "processed": 0,
        "corrected": corrected,
        "remaining": remaining,
    }

    def _run_batch(
        questions_batch: list,
        label: str,
        call_ai,
        apply_result,
    ) -> None:
        """Traite un lot de questions avec la fonction AI et l'applicateur fournis."""
        batch_total = len(questions_batch)
        if batch_total == 0:
            context.log(f"{label} : aucune question à traiter.")
            return
        context.log(f"{label} : {batch_total} question(s) à traiter.")

        def _process(item: Tuple[int, Dict[str, object]]) -> None:
            index, question = item
            context.wait_if_paused()
            qid = question.get("id")
            context.log(f"[{index}/{batch_total}] {label} — question {qid}.")
            try:
                responses = call_ai([question])
            except Exception as exc:
                context.log(f"Erreur OpenAI pour la question {qid}: {exc}")
                return
            if not responses:
                context.log(f"Aucune réponse obtenue pour la question {qid}.")
                return
            result = responses[0] or {}
            try:
                updated = apply_result(result)
            except AnswerTooLongError as exc:
                context.log(f"Question {qid} à compléter à la main : {exc}.")
                updated = False
            except Exception as exc:
                context.log(f"Erreur base de données pour la question {qid}: {exc}")
                return
            try:
                with counters_lock:
                    state["processed"] += 1
                    if updated:
                        state["corrected"] = (
                            min(total, state["corrected"] + 1)
                            if total
                            else state["corrected"] + 1
                        )
                        state["remaining"] = max(state["remaining"] - 1, 0)
                    current_processed = state["processed"]
                    current_corrected = state["corrected"]
                    current_remaining = state["remaining"]
                if updated:
                    context.log(f"Question {qid} mise à jour.")
                else:
                    context.log(f"Aucune modification pour la question {qid}.")
                context.update_counters(
                    total=total,
                    corrected=current_corrected,
                    remaining=current_remaining,
                    processed=current_processed,
                )
            except Exception as exc:
                context.log(f"Erreur de compteurs pour la question {qid}: {exc}")
            time.sleep(API_REQUEST_DELAY)

        items_list: Iterable[Tuple[int, Dict[str, object]]] = enumerate(
            questions_batch, start=1
        )
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(_process, item) for item in items_list]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as exc:
                    context.log(f"Erreur inattendue dans un thread de traitement: {exc}")

        context.log(f"{label} terminé.")

    if action == "auto":
        import re as _re
        from edit_questions import extract_image_urls as _extract_urls

        # ── Phase 0 : détecter et supprimer les questions absurdes ───────────
        # Une question "absurde" est une question qui référence un exhibit /
        # diagramme / scénario absent de son texte et sans image attachée,
        # la rendant inévaluable (ex : "With the following exhibit [Nothing]…").
        # On filtre d'abord par heuristique textuelle pour limiter les appels IA,
        # puis l'IA confirme ou infirme chaque candidat.
        _SUSPICIOUS = _re.compile(
            r"\b(exhibit|diagram|figure|scenario|table|screenshot"
            r"|refer to|as shown|following|above|below|ci-dessous|ci-contre)\b"
            r"|\[nothing\]|\[n/?a\]|\[image\]|\[exhibit\]",
            _re.IGNORECASE,
        )
        all_missing_raw = db.get_questions_without_answers(cert_id)
        suspicious = []
        clean_missing = []
        for q in all_missing_raw:
            urls = _extract_urls(q.get("text") or "")
            q["image_urls"] = urls
            q["has_image"] = bool(urls)
            if not urls and _SUSPICIOUS.search(q.get("text") or ""):
                suspicious.append(q)
            else:
                clean_missing.append(q)

        invalid_ids: list[int] = []
        if suspicious:
            context.log(
                f"Phase 0 – {len(suspicious)} question(s) suspecte(s) soumises à validation IA."
            )
            phase0_lock = Lock()

            def _validate_question(item: Tuple[int, Dict[str, object]]) -> None:
                _, q = item
                qid = q.get("id")
                context.wait_if_paused()
                try:
                    results = detect_invalid_questions(provider_name, cert_name, [q])
                except Exception as exc:
                    context.log(f"Phase 0 – Erreur validation question {qid}: {exc}")
                    return
                if results and results[0].get("is_valid") is False:
                    with phase0_lock:
                        invalid_ids.append(qid)
                    context.log(f"Phase 0 – Question {qid} marquée INVALIDE (sera supprimée).")
                else:
                    with phase0_lock:
                        clean_missing.append(q)
                time.sleep(API_REQUEST_DELAY)

            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [
                    executor.submit(_validate_question, item)
                    for item in enumerate(suspicious, start=1)
                ]
                for future in as_completed(futures):
                    future.result()

        if invalid_ids:
            deleted = db.delete_questions_by_ids(invalid_ids)
            context.log(f"Phase 0 – {deleted} question(s) absurde(s) supprimée(s).")
            with counters_lock:
                state["remaining"] = max(state["remaining"] - deleted, 0)
                context.update_counters(
                    total=total,
                    corrected=state["corrected"],
                    remaining=state["remaining"],
                    processed=state["processed"],
                )

        # ── Phase 1 : compléter les questions sans réponse ────────────────────
        # Pour chaque question sans réponse valide :
        #   • Si elle contient des images → Vision AI pour extraire les choix
        #   • Sinon                       → AI texte selon la nature
        all_missing = clean_missing
        with_images = [q for q in all_missing if q.get("image_urls")]
        without_images = [q for q in all_missing if not q.get("image_urls")]

        context.log(
            f"Phase 1 – {len(all_missing)} question(s) sans réponse "
            f"({len(with_images)} avec images, {len(without_images)} sans image)."
        )

        # Questions avec images → Vision AI
        _run_batch(
            with_images,
            "Phase 1a – Extraction des réponses par Vision AI",
            lambda qs: extract_answers_from_image(provider_name, cert_name, qs),
            lambda result: (
                db.add_answers(
                    result.get("question_id"),
                    [
                        {k: v for k, v in {
                            "value": a.get("value", ""),
                            "target": a.get("target") or None,
                            "isok": a.get("isok", 0),
                        }.items() if not (k == "target" and v is None)}
                        for a in result.get("answers", [])
                    ],
                )
                or bool(result.get("answers"))
            ),
        )

        # Questions sans image → AI texte, routées selon la nature de la question.
        # nature=5 (drag-n-drop) → mode 'drag'
        # nature=4 (matching)    → mode 'matching'
        # Les autres natures (QCM, TrueFalse…) sans image ni réponse sont ignorées :
        # l'IA n'a pas assez de contexte pour inventer des choix de réponse sans support visuel.
        drag_questions    = [q for q in without_images if int(q.get('nature') or 0) == 5]
        matching_questions = [q for q in without_images if int(q.get('nature') or 0) == 4]

        _run_batch(
            drag_questions,
            "Phase 1b – Génération des réponses drag-n-drop par AI texte",
            lambda qs: correct_questions(provider_name, cert_name, qs, "drag"),
            lambda result: (
                db.add_answers(result.get("question_id"), result.get("answers", []))
                or bool(result.get("answers"))
            ),
        )
        _run_batch(
            matching_questions,
            "Phase 1b – Génération des réponses matching par AI texte",
            lambda qs: correct_questions(provider_name, cert_name, qs, "matching"),
            lambda result: (
                db.add_answers(result.get("question_id"), result.get("answers", []))
                or bool(result.get("answers"))
            ),
        )

        # ── Phase 2 : attribuer la bonne réponse ─────────────────────────────
        questions_to_assign = db.get_questions_without_correct_answer(cert_id)
        _run_batch(
            questions_to_assign,
            "Phase 2 – Attribution des bonnes réponses",
            lambda qs: correct_questions(provider_name, cert_name, qs, "assign"),
            lambda result: (
                db.mark_answers_correct(
                    result.get("question_id"), result.get("answer_ids", [])
                )
                or bool(result.get("answer_ids"))
            ),
        )

        context.log("Correction automatique complète terminée.")
        return

    # ── Actions classiques (assign / drag / matching) ────────────────────────
    if action == "assign":
        questions = db.get_questions_without_correct_answer(cert_id)

        def _apply_result(result):
            answer_ids = result.get("answer_ids", [])
            db.mark_answers_correct(result.get("question_id"), answer_ids)
            return bool(answer_ids)

        task_label = "Attribuer les réponses correctes"
    elif action == "drag":
        questions = db.get_questions_without_answers_by_nature(
            cert_id, db.nature_mapping['drag-n-drop']
        )

        def _apply_result(result):
            answers = result.get("answers", [])
            db.add_answers(result.get("question_id"), answers)
            return bool(answers)

        task_label = "Compléter les questions drag-n-drop"
    else:
        questions = db.get_questions_without_answers_by_nature(
            cert_id, db.nature_mapping['matching']
        )

        def _apply_result(result):
            answers = result.get("answers", [])
            db.add_answers(result.get("question_id"), answers)
            return bool(answers)

        task_label = "Compléter les questions matching"

    _run_batch(
        questions,
        task_label,
        lambda qs: correct_questions(provider_name, cert_name, qs, action),
        _apply_result,
    )


@celery_app.task(bind=True, name="fix.run")
def run_fix_job(self, provider_id: int, cert_id: int, action: str) -> None:
    """Celery task wrapper for :func:`run_fix`."""

    job_id = self.request.id
    context = JobContext(job_store, job_id)

    set_cached_status(job_id, "running")
    try:
        job_store.set_status(job_id, "running")
    except JobStoreError:
        initialise_job(
            job_store,
            job_id=job_id,
            description="fix-certification",
            metadata={
                "provider_id": provider_id,
                "cert_id": cert_id,
                "action": action,
            },
        )
        job_store.set_status(job_id, "running")

    try:
        run_fix(context, provider_id, cert_id, action)
    except Exception as exc:  # pragma: no cover - propagated to Celery
        context.set_status("failed", error=str(exc))
        raise
    else:
        context.set_status("completed")


def _start_fix_job_inline(job_id: str, provider_id: int, cert_id: int, action: str):
    """Launch the fix workflow in a local background thread and return a response."""

    def _run_inline() -> None:
        context = JobContext(job_store, job_id)
        set_cached_status(job_id, "running")
        try:
            job_store.set_status(job_id, "running")
        except JobStoreError:
            initialise_job(
                job_store,
                job_id=job_id,
                description="fix-certification",
                metadata={
                    "provider_id": provider_id,
                    "cert_id": cert_id,
                    "action": action,
                },
            )
            job_store.set_status(job_id, "running")

        try:
            run_fix(context, provider_id, cert_id, action)
        except Exception as inline_exc:  # pragma: no cover - surfaced via job status
            app.logger.exception(
                "Inline fix job failed: provider_id=%s cert_id=%s", provider_id, cert_id
            )
            context.set_status("failed", error=str(inline_exc))
        else:
            context.set_status("completed")

    threading.Thread(
        target=_run_inline,
        name=f"fix-inline-{job_id}",
        daemon=True,
    ).start()

    return jsonify({"status": "queued", "job_id": job_id, "mode": "inline"})


@app.route("/fix/process", methods=["POST"])
def fix_process():
    provider_id = request.form.get("provider_id", type=int)
    cert_id = request.form.get("cert_id", type=int)
    action = request.form.get("action", type=str) or "assign"

    if provider_id is None or cert_id is None:
        return jsonify({"error": "provider_id and cert_id are required"}), 400

    job_id = initialise_job(
        job_store,
        job_id=uuid.uuid4().hex,
        description="fix-certification",
        metadata={"provider_id": provider_id, "cert_id": cert_id, "action": action},
    )

    if _is_task_queue_disabled():
        return _start_fix_job_inline(job_id, provider_id, cert_id, action)

    try:
        run_fix_job.apply_async(args=(provider_id, cert_id, action), task_id=job_id)
    except QUEUE_EXCEPTIONS as exc:  # pragma: no cover - defensive, surfaced to client
        app.logger.exception(
            "Unable to enqueue fix job: provider_id=%s cert_id=%s; falling back to inline execution",
            provider_id,
            cert_id,
        )
        _disable_task_queue(str(exc))
        return _start_fix_job_inline(job_id, provider_id, cert_id, action)
    except Exception as exc:
        if getattr(celery_app.conf, "task_always_eager", False):
            app.logger.exception(
                "Fix job failed during eager execution: provider_id=%s cert_id=%s",
                provider_id,
                cert_id,
            )
            try:
                status = job_store.get_status(job_id) or {}
            except JobStoreError:
                status = {}
            payload = {"status": status.get("status", "failed"), "job_id": job_id}
            error = status.get("error") or str(exc)
            if error:
                payload["error"] = error
            return jsonify(payload)
        raise

    return jsonify({"status": "queued", "job_id": job_id})


def _load_job_status(job_id: str):
    """Return job state or a JSON error response when unavailable."""
    cached = get_cached_status(job_id)

    try:
        data = job_store.get_status(job_id)
    except JobStoreError as exc:
        app.logger.exception("Job %s: unable to fetch status from store", job_id)
        if cached is not None:
            app.logger.warning(
                "Job %s: returning cached status because the job store is unavailable", job_id
            )
            return cached, None, None
        return None, jsonify({"error": "job store unavailable", "details": str(exc)}), 503
    if data is None:
        if cached is not None:
            app.logger.warning(
                "Job %s: job store returned no data; using cached snapshot instead", job_id
            )
            return cached, None, None
        return None, jsonify({"error": "unknown job id"}), 404
    cache_job_snapshot(job_id, data)

    return data, None, None


@app.route("/schedule/status/<job_id>", methods=["GET"])
def schedule_status(job_id):
    data, error_response, status = _load_job_status(job_id)
    if error_response is not None:
        return error_response, status
    return jsonify(data)


@app.route("/fix/status/<job_id>", methods=["GET"])
def fix_status(job_id):
    data, error_response, status = _load_job_status(job_id)
    if error_response is not None:
        return error_response, status
    return jsonify(data)


@app.route("/api/mcp/fix", methods=["POST"])
def mcp_fix_process():
    """Trigger the fix workflow for MCP automation."""

    payload = request.get_json(silent=True) or {}
    provider_id = payload.get("provider_id")
    cert_id = payload.get("cert_id")
    action = payload.get("action", "assign") or "assign"

    try:
        provider_id = int(provider_id)
        cert_id = int(cert_id)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "provider_id et cert_id requis"}), 400

    if action not in {"assign", "drag", "matching", "auto"}:
        return jsonify({"status": "error", "message": "action invalide"}), 400

    job_id = uuid.uuid4().hex
    try:
        run_fix_job.apply_async(args=(provider_id, cert_id, action), task_id=job_id)
        return jsonify({"status": "queued", "job_id": job_id})
    except Exception:  # pragma: no cover - fallback when celery is unavailable
        return _start_fix_job_inline(job_id, provider_id, cert_id, action)


@app.route("/api/mcp/fix/status/<job_id>", methods=["GET"])
def mcp_fix_status(job_id):
    """Return the status of a fix job for MCP."""

    return fix_status(job_id)


@app.route("/api/mcp/certifications/<int:cert_id>/populate-questions", methods=["POST"])
def mcp_populate_questions(cert_id: int):
    """Trigger the MCP population workflow for low-count domains."""

    payload = request.get_json(silent=True) or {}
    provider_id = payload.get("provider_id")

    try:
        provider_id = int(provider_id)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "provider_id requis"}), 400

    metadata = {
        "provider_id": provider_id,
        "cert_id": cert_id,
        "distribution": MCP_POPULATE_DISTRIBUTION,
        "apply_addition": True,
        "domain_min_questions": MCP_POPULATE_MIN_QUESTIONS,
        "domain_max_questions": MCP_POPULATE_MAX_QUESTIONS,
    }

    job_id = initialise_job(
        job_store,
        job_id=uuid.uuid4().hex,
        description="mcp-populate-questions",
        metadata=metadata,
    )

    if _is_task_queue_disabled():
        return _start_population_mcp_locally(job_id, provider_id, cert_id)

    try:
        run_population_mcp_job.apply_async(
            args=(provider_id, cert_id),
            task_id=job_id,
        )
    except QUEUE_EXCEPTIONS as exc:  # pragma: no cover - defensive, surfaced to client
        app.logger.exception(
            "Unable to enqueue MCP population job: provider_id=%s cert_id=%s",
            provider_id,
            cert_id,
        )
        _disable_task_queue(str(exc))
        return _start_population_mcp_locally(
            job_id,
            provider_id,
            cert_id,
            error=exc,
        )
    except Exception as exc:
        if getattr(celery_app.conf, "task_always_eager", False):
            app.logger.exception(
                "MCP population job failed during eager execution: provider_id=%s cert_id=%s",
                provider_id,
                cert_id,
            )
            try:
                status = job_store.get_status(job_id) or {}
            except JobStoreError:
                status = {}
            response_payload = {"status": status.get("status", "failed"), "job_id": job_id}
            error = status.get("error") or str(exc)
            if error:
                response_payload["error"] = error
            return jsonify(response_payload)
        raise

    return jsonify({"status": "queued", "job_id": job_id})


@app.route("/api/mcp/certifications/<int:cert_id>/remove-duplicates", methods=["POST"])
def mcp_remove_duplicates(cert_id: int):
    """Detect and remove exact duplicate questions for a certification.

    Uses the same perceptual-hash composite key as the UI 'Vérifier et
    supprimer les doublons' button:
    - Groups questions by (normalised text, answer signature, visual image hash).
    - Within each group keeps the question that has an image; if none (or all)
      have an image, keeps the one with the lowest id (oldest).
    - Bulk-deletes the rest.

    Returns
    -------
    JSON  {"status": "ok", "groups_found": int, "deleted": int}
    """
    # ── 1. Fetch duplicate groups via the verify endpoint ──────────────────
    verify_data, verify_status = _call_internal(
        "/edit-question/api/duplicates/verify",
        "GET",
        {"certification_id": cert_id},
    )
    if verify_status >= 400:
        return jsonify(
            {"status": "error", "message": "Échec de la vérification des doublons.", "detail": verify_data}
        ), verify_status

    groups = (verify_data or {}).get("groups") or []
    if not groups:
        return jsonify({"status": "ok", "groups_found": 0, "deleted": 0})

    # ── 2. Determine which ids to delete (keep image > keep oldest) ────────
    ids_to_delete: list[int] = []
    for group in groups:
        items = group.get("items") or []
        if len(items) < 2:
            continue
        # Sort: has_image DESC (True=1 > False=0), then id ASC (oldest first)
        sorted_items = sorted(items, key=lambda q: (-int(bool(q.get("has_image"))), q["id"]))
        # Keep sorted_items[0], delete the rest
        ids_to_delete.extend(item["id"] for item in sorted_items[1:])

    if not ids_to_delete:
        return jsonify({"status": "ok", "groups_found": len(groups), "deleted": 0})

    # ── 3. Bulk-delete ─────────────────────────────────────────────────────
    delete_data, delete_status = _call_internal(
        "/edit-question/api/questions/bulk-delete",
        "POST",
        {"question_ids": ids_to_delete},
    )
    if delete_status >= 400:
        return jsonify(
            {"status": "error", "message": "Échec de la suppression des doublons.", "detail": delete_data}
        ), delete_status

    deleted_count = (delete_data or {}).get("deleted_count", len(ids_to_delete))
    return jsonify({
        "status": "ok",
        "groups_found": len(groups),
        "deleted": deleted_count,
    })


MCP_TOOLS = {
    "unpublished_certifications": {"method": "GET", "endpoint": "/api/mcp/unpublished-certifications"},
    "sync_domains": {"method": "POST", "endpoint": "/modules/api/mcp/certifications/{cert_id}/sync-domains"},
    "import_local_pdfs": {"method": "POST", "endpoint": "/pdf/api/mcp/import-local"},
    "relocate_questions": {"method": "POST", "endpoint": "/reloc/api/mcp/relocate"},
    "generate_blueprints": {
        "method": "POST",
        "endpoint": "/blueprints/api/mcp/certifications/{cert_id}/generate-blueprints",
    },
    "publish_course_art": {
        "method": "POST",
        "endpoint": "/articles/api/mcp/certifications/{cert_id}/course-art",
    },
    "populate_questions": {
        "method": "POST",
        "endpoint": "/api/mcp/certifications/{cert_id}/populate-questions",
    },
    "remove_duplicates": {
        "method": "POST",
        "endpoint": "/api/mcp/certifications/{cert_id}/remove-duplicates",
    },
    "auto_correct": {
        "method": "POST",
        "endpoint": "/api/mcp/fix",
        "description": "Correction automatique complète (Phase 0: suppression absurdes, Phase 1: extraction réponses, Phase 2: assignation).",
    },
}

MCP_RUN_HISTORY: list[dict] = []


def _call_internal(endpoint: str, method: str, payload: dict | None = None) -> tuple[dict, int]:
    payload = payload or {}
    headers = {}
    token = os.getenv("MCP_API_TOKEN")
    if token:
        headers["X-MCP-Token"] = token
    with app.test_client() as client:
        if method.upper() == "GET":
            response = client.get(
                endpoint,
                query_string=payload,
                follow_redirects=True,
                headers=headers,
            )
        else:
            response = client.post(
                endpoint,
                json=payload,
                follow_redirects=True,
                headers=headers,
            )
        try:
            data = response.get_json(silent=True)
        except Exception:
            data = {"raw": response.get_data(as_text=True)}
        if data is None:
            data = {"raw": response.get_data(as_text=True)}
    return data, response.status_code


def _extract_mcp_error_message(data: object) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in ("message", "error", "details", "detail", "reason"):
        value = data.get(key)
        if value:
            return str(value)
    if data.get("status") == "error":
        return "Erreur MCP sans message détaillé."
    return None


def _build_mcp_plan(payload: dict) -> tuple[dict, int]:
    cert_id = payload.get("cert_id")
    provider_id = payload.get("provider_id")
    source_module_id = payload.get("source_module_id")
    code_cert = (payload.get("code_cert") or "").strip()

    if cert_id is not None:
        try:
            cert_id = int(cert_id)
        except (TypeError, ValueError):
            return {"status": "error", "message": "cert_id invalide"}, 400

    if provider_id is not None:
        try:
            provider_id = int(provider_id)
        except (TypeError, ValueError):
            return {"status": "error", "message": "provider_id invalide"}, 400

    if source_module_id is not None:
        try:
            source_module_id = int(source_module_id)
        except (TypeError, ValueError):
            return {"status": "error", "message": "source_module_id invalide"}, 400

    reports = db.get_unpublished_certifications_report()
    eligible = [row for row in reports if row.get("automation_eligible")]
    targets: list[dict] = []

    if cert_id is None:
        if provider_id is not None:
            eligible = [
                row for row in eligible if row.get("provider_id") == provider_id
            ]
        if not eligible:
            return (
                {
                    "status": "error",
                    "message": "Aucune certification éligible disponible.",
                },
                404,
            )
        targets = eligible
    else:
        target = next((row for row in reports if row["cert_id"] == cert_id), None)
        if not target:
            return {"status": "error", "message": "Certification introuvable"}, 404
        if provider_id is not None and target.get("provider_id") != provider_id:
            return {"status": "error", "message": "provider_id incohérent"}, 400
        if not target.get("automation_eligible"):
            return (
                {
                    "status": "error",
                    "message": "Certification non éligible (pub != 2).",
                    "pub_status": target.get("pub_status"),
                },
                409,
            )
        targets = [target]

    plan: list[dict] = []

    for target in targets:
        cert_id = target.get("cert_id")
        cert_name = target.get("cert_name")
        target_provider_id = target.get("provider_id")
        cert_domains = db.get_domains_by_certification(cert_id)
        has_domains = bool(cert_domains)
        cert_source_module_id = source_module_id
        if not cert_source_module_id:
            cert_source_module_id = target.get("default_module_id")
            if not cert_source_module_id and cert_domains:
                cert_source_module_id = cert_domains[0][0]

        if not has_domains:
            plan.append(
                {
                    "step": 3,
                    "name": f"sync_domains ({cert_name})" if cert_name else "sync_domains",
                    "endpoint": f"/modules/api/mcp/certifications/{cert_id}/sync-domains",
                    "method": "POST",
                    "payload": {},
                    "cert_id": cert_id,
                }
            )

        plan.extend(
            [
                {
                    "step": 4,
                    "name": f"import_pdf_local ({cert_name})" if cert_name else "import_pdf_local",
                    "endpoint": "/pdf/api/mcp/import-local",
                    "method": "POST",
                    "payload": {
                        "cert_id": cert_id,
                        "code_cert": code_cert or target.get("code_cert"),
                        "file_paths": payload.get("file_paths"),
                        "search_root": payload.get("search_root", "C:\\\\dumps\\\\dumps"),
                    },
                    "cert_id": cert_id,
                },
                {
                    "step": 5,
                    "name": f"relocate_questions ({cert_name})" if cert_name else "relocate_questions",
                    "endpoint": "/reloc/api/mcp/relocate",
                    "method": "POST",
                    "payload": {
                        "source_module_id": cert_source_module_id,
                        "destination_cert_id": cert_id,
                        "batch_size": payload.get("batch_size", 10),
                        "workers": payload.get("workers", 4),
                    },
                    "cert_id": cert_id,
                },
                {
                    "step": 6,
                    "name": f"remove_duplicates ({cert_name})" if cert_name else "remove_duplicates",
                    "endpoint": f"/api/mcp/certifications/{cert_id}/remove-duplicates",
                    "method": "POST",
                    "payload": {},
                    "cert_id": cert_id,
                },
                {
                    "step": 7,
                    "name": f"auto_correct ({cert_name})" if cert_name else "auto_correct",
                    "endpoint": "/api/mcp/fix",
                    "method": "POST",
                    "payload": {
                        "provider_id": target_provider_id,
                        "cert_id": cert_id,
                        "action": "auto",
                    },
                    "cert_id": cert_id,
                },
                {
                    "step": 8,
                    "name": f"generate_blueprints ({cert_name})" if cert_name else "generate_blueprints",
                    "endpoint": f"/blueprints/api/mcp/certifications/{cert_id}/generate-blueprints",
                    "method": "POST",
                    "payload": {
                        "mode": payload.get("blueprint_mode", "missing"),
                        "module_ids": payload.get("blueprint_module_ids"),
                    },
                    "cert_id": cert_id,
                },
                {
                    "step": 9,
                    "name": f"publish_course_art ({cert_name})" if cert_name else "publish_course_art",
                    "endpoint": f"/articles/api/mcp/certifications/{cert_id}/course-art",
                    "method": "POST",
                    "payload": {
                        "provider_id": target_provider_id,
                    },
                    "cert_id": cert_id,
                    "finalize_pub": True,
                },
                {
                    "step": 10,
                    "name": f"populate_questions ({cert_name})" if cert_name else "populate_questions",
                    "endpoint": f"/api/mcp/certifications/{cert_id}/populate-questions",
                    "method": "POST",
                    "payload": {
                        "provider_id": target_provider_id,
                    },
                    "cert_id": cert_id,
                },
            ]
        )

    response_payload = {"status": "ok", "certifications": targets, "plan": plan}
    if len(targets) == 1:
        response_payload["certification"] = targets[0]

    return response_payload, 200


def _execute_mcp_plan(
    context: JobContext,
    payload: dict,
    plan_data: dict,
    *,
    stop_on_error: bool = True,
) -> list[dict]:
    """Run MCP plan steps and return the results list."""

    results: list[dict] = []
    steps = plan_data.get("plan", []) or []
    total_steps = len(steps)
    failed_steps: list[int] = []
    skipped_certifications: dict[int, dict] = {}
    skipped_step_endpoints: dict[int, set[str]] = {}
    break_line_mode = bool(payload.get("break_line"))
    context.update_counters(
        total_steps=total_steps,
        completed_steps=0,
        progress=0,
        current_step=None,
        current_name=None,
    )

    for idx, step in enumerate(steps, start=1):
        context.wait_if_paused()
        endpoint = step.get("endpoint")
        method = step.get("method", "POST")
        step_payload = step.get("payload") or {}
        cert_id = step.get("cert_id")
        skip_for_cert = cert_id and cert_id in skipped_certifications
        skip_for_step = (
            cert_id
            and cert_id in skipped_step_endpoints
            and endpoint in skipped_step_endpoints[cert_id]
        )
        if skip_for_cert or skip_for_step:
            skipped_info = (
                skipped_certifications.get(cert_id)
                or {
                    "message": "Étape ignorée (mode Break line).",
                    "reason": "Mode Break line actif après échec import PDF.",
                    "blocked_by": {
                        "endpoint": "/pdf/api/mcp/import-local",
                    },
                }
            )
            entry = {
                "step": step.get("step"),
                "name": step.get("name"),
                "endpoint": endpoint,
                "status_code": 204,
                "result": {
                    "status": "skipped",
                    "message": skipped_info.get("message", "Étape ignorée après erreur."),
                },
                "diagnostic": {
                    "status": "blocked",
                    "blocked_by": skipped_info.get("blocked_by"),
                    "reason": skipped_info.get("reason"),
                },
            }
            results.append(entry)
            progress = round((idx / total_steps) * 100, 1) if total_steps else 100
            context.update_counters(
                completed_steps=idx,
                progress=progress,
                last_status=204,
                failed_steps=failed_steps,
            )
            continue
        context.update_counters(
            current_step=idx,
            current_name=step.get("name"),
            current_endpoint=endpoint,
        )
        context.log(f"Étape {idx}/{total_steps}: {step.get('name')} → {endpoint}")
        data, status = _call_internal(endpoint, method, step_payload)
        entry = {
            "step": step.get("step"),
            "name": step.get("name"),
            "endpoint": endpoint,
            "status_code": status,
            "result": data,
        }
        diagnostic_message = None
        if status >= 400:
            diagnostic_message = _extract_mcp_error_message(data)
            if diagnostic_message:
                entry["diagnostic"] = {
                    "status": "failed",
                    "reason": diagnostic_message,
                }
        results.append(entry)
        if status >= 400:
            failed_steps.append(idx)
            skip_reason = "Étape ignorée après l'échec d'une étape précédente."
            skip_only_relocate_and_fix = False
            if (
                endpoint == "/pdf/api/mcp/import-local"
                and status == 404
                and isinstance(data, dict)
            ):
                message = str(data.get("message") or "")
                if "Aucun PDF trouvé" in message or "Fichier introuvable" in message:
                    if break_line_mode:
                        skip_reason = (
                            "Import PDF local: aucun fichier trouvé, mode Break line actif, "
                            "les étapes relocate/fix sont ignorées pour cette certification."
                        )
                        skip_only_relocate_and_fix = True
                    else:
                        skip_reason = (
                            "Import PDF local: aucun fichier trouvé, "
                            "les étapes suivantes pour cette certification sont ignorées."
                        )
            if cert_id:
                if skip_only_relocate_and_fix:
                    skipped_step_endpoints[cert_id] = {
                        "/reloc/api/mcp/relocate",
                        "/api/mcp/fix",
                        f"/api/mcp/certifications/{cert_id}/remove-duplicates",
                    }
                else:
                    skipped_certifications[cert_id] = {
                        "message": skip_reason,
                        "reason": diagnostic_message,
                        "blocked_by": {
                            "step": step.get("step"),
                            "name": step.get("name"),
                            "endpoint": endpoint,
                            "status_code": status,
                        },
                    }
                context.log(f"Certification {cert_id}: {skip_reason}")
        if step.get("finalize_pub") and step.get("cert_id") and status < 400:
            cert_id = step.get("cert_id")
            try:
                db.update_certification_pub(cert_id, 3)
                context.log(
                    f"Certification {cert_id}: pub mis à jour à 3 après orchestration."
                )
            except Exception as exc:  # pragma: no cover - defensive logging only
                context.log(
                    f"Certification {cert_id}: échec mise à jour pub → {exc}"
                )
        progress = round((idx / total_steps) * 100, 1) if total_steps else 100
        context.update_counters(
            completed_steps=idx,
            progress=progress,
            last_status=status,
            failed_steps=failed_steps,
        )
        if stop_on_error and status >= 400 and not cert_id:
            raise RuntimeError(f"Étape {step.get('name')} échouée (status {status}).")

    return results


def _launch_mcp_run_inline(
    job_id: str,
    payload: dict,
    plan_data: dict,
    *,
    stop_on_error: bool = True,
) -> str:
    """Run MCP plan in a local background thread."""

    def _run_inline() -> None:
        context = JobContext(job_store, job_id)
        set_cached_status(job_id, "running")
        initialise_job(
            job_store,
            job_id=job_id,
            description="mcp-run",
            metadata={
                "cert_id": payload.get("cert_id"),
                "provider_id": payload.get("provider_id"),
                "steps": len(plan_data.get("plan", []) or []),
            },
        )
        job_store.set_status(job_id, "running")
        try:
            results = _execute_mcp_plan(
                context,
                payload,
                plan_data,
                stop_on_error=stop_on_error,
            )
        except Exception as exc:  # pragma: no cover - defensive logging only
            app.logger.exception("MCP run échoué")
            context.set_status("failed", error=str(exc))
            MCP_RUN_HISTORY.append(
                {
                    "timestamp": datetime.utcnow().isoformat(),
                    "status": "error",
                    "job_id": job_id,
                    "results": results if "results" in locals() else [],
                }
            )
        else:
            context.set_status("completed")
            MCP_RUN_HISTORY.append(
                {
                    "timestamp": datetime.utcnow().isoformat(),
                    "status": "ok",
                    "job_id": job_id,
                    "results": results,
                }
            )

    threading.Thread(
        target=_run_inline,
        name=f"mcp-run-{job_id}",
        daemon=True,
    ).start()
    return job_id


def _enqueue_mcp_run(
    payload: dict,
    stop_on_error: bool,
    plan_data: dict,
    *,
    job_id: str | None = None,
) -> dict:
    """Enqueue an MCP run using Celery or fallback to inline."""

    job_id = job_id or uuid.uuid4().hex

    if _is_task_queue_disabled():
        _launch_mcp_run_inline(job_id, payload, plan_data, stop_on_error=stop_on_error)
        return {"status": "queued", "job_id": job_id, "mode": "inline"}

    try:
        async_result = mcp_run_job.apply_async(
            args=(payload, stop_on_error, plan_data),
            task_id=job_id,
        )
    except QUEUE_EXCEPTIONS as exc:  # pragma: no cover - defensive
        _disable_task_queue(exc)
        _launch_mcp_run_inline(job_id, payload, plan_data, stop_on_error=stop_on_error)
        return {"status": "queued", "job_id": job_id, "mode": "inline"}

    if getattr(celery_app.conf, "task_always_eager", False):
        return {"status": "queued", "job_id": job_id, "mode": "eager"}

    return {"status": "queued", "job_id": async_result.id, "mode": "celery"}


@app.route("/api/mcp/orchestrate", methods=["POST"])
def mcp_orchestrate():
    """Return an orchestration plan for MCP automation."""

    payload = request.get_json(silent=True) or {}
    data, status = _build_mcp_plan(payload)
    return jsonify(data), status


@app.route("/api/mcp/tools", methods=["GET"])
def mcp_tools():
    """List MCP tools exposed by the API."""

    return jsonify(
        {
            "tools": [
                {"name": name, **config} for name, config in MCP_TOOLS.items()
            ]
        }
    )


@app.route("/api/mcp/call", methods=["POST"])
def mcp_call():
    """Call a registered MCP tool by name."""

    payload = request.get_json(silent=True) or {}
    tool = payload.get("tool")
    tool_payload = payload.get("payload") or {}

    if tool not in MCP_TOOLS:
        return jsonify({"status": "error", "message": "tool inconnu"}), 400

    config = MCP_TOOLS[tool]
    endpoint = config["endpoint"]
    if "{cert_id}" in endpoint:
        cert_id = tool_payload.get("cert_id")
        try:
            cert_id = int(cert_id)
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "cert_id requis"}), 400
        endpoint = endpoint.format(cert_id=cert_id)

    data, status = _call_internal(endpoint, config["method"], tool_payload)
    return jsonify({"status": "ok", "result": data, "status_code": status})


@app.route("/api/mcp/run", methods=["POST"])
def mcp_run():
    """Execute the MCP plan sequentially in the background."""

    payload = request.get_json(silent=True) or {}
    stop_on_error = payload.get("stop_on_error", True)
    plan_data, plan_status = _build_mcp_plan(payload)
    if plan_status != 200:
        return jsonify({"status": "error", "result": plan_data}), plan_status

    job_info = _enqueue_mcp_run(payload, stop_on_error, plan_data)
    return jsonify(
        {
            "status": "queued",
            "job": job_info,
            "plan": plan_data.get("plan", []),
        }
    )


@app.route("/api/mcp/run/history", methods=["GET"])
def mcp_run_history():
    """Return recent MCP run history."""

    limit = request.args.get("limit", default=20, type=int)
    if limit <= 0:
        limit = 20
    return jsonify({"runs": MCP_RUN_HISTORY[-limit:]})


@celery_app.task(bind=True, name="mcp.run")
def mcp_run_job(self, payload: dict, stop_on_error: bool, plan_data: dict) -> None:
    """Celery task wrapper for MCP run."""

    job_id = self.request.id
    context = JobContext(job_store, job_id)
    set_cached_status(job_id, "running")
    try:
        initialise_job(
            job_store,
            job_id=job_id,
            description="mcp-run",
            metadata={
                "cert_id": payload.get("cert_id"),
                "provider_id": payload.get("provider_id"),
                "steps": len(plan_data.get("plan", []) or []),
            },
        )
        job_store.set_status(job_id, "running")
    except JobStoreError:
        app.logger.warning(
            "MCP run %s: job store indisponible, poursuite en mode cache local.",
            job_id,
        )

    try:
        results = _execute_mcp_plan(
            context,
            payload,
            plan_data,
            stop_on_error=stop_on_error,
        )
    except Exception as exc:  # pragma: no cover - defensive logging only
        app.logger.exception("MCP run échoué")
        context.set_status("failed", error=str(exc))
        MCP_RUN_HISTORY.append(
            {
                "timestamp": datetime.utcnow().isoformat(),
                "status": "error",
                "job_id": job_id,
                "results": results if "results" in locals() else [],
            }
        )
        return

    context.set_status("completed")
    MCP_RUN_HISTORY.append(
        {
            "timestamp": datetime.utcnow().isoformat(),
            "status": "ok",
            "job_id": job_id,
            "results": results,
        }
    )


@app.route("/api/mcp/run/status/<job_id>", methods=["GET"])
def mcp_run_status(job_id: str):
    """Return status for an MCP run job."""

    data, error_response, status = _load_job_status(job_id)
    if error_response is not None:
        return error_response, status
    return jsonify(data)


def run_population(
    context: JobContext,
    provider_id: int,
    cert_id: int,
    distribution: Optional[Dict[str, Dict[str, Dict[str, int]]]] = None,
    *,
    apply_addition: bool = False,
) -> None:
    """Execute the population process for a certification."""

    providers = {pid: name for pid, name in db.get_providers()}
    provider_name = providers.get(provider_id)
    if not provider_name:
        message = f"Provider with id {provider_id} not found."
        context.log(message)
        raise ValueError(message)

    certifications = {cid: name for cid, name in db.get_certifications_by_provider(provider_id)}
    cert_name = certifications.get(cert_id)
    if not cert_name:
        message = f"Certification with id {cert_id} not found."
        context.log(message)
        raise ValueError(message)

    context.update_counters(
        analysis="",
        domainsProcessed=0,
        totalDomains=0,
        totalQuestions=0,
    )

    # Certification analysis
    try:
        analysis_result = analyze_certif(provider_name, cert_name)
        analysis = {k: str(v).strip('"') for k, v in analysis_result.items()}
        log_analysis = f"Certification analysis: {analysis}"
    except Exception as exc:
        analysis = {}
        log_analysis = f"Certification analysis unavailable: {exc}"

    distribution_map = distribution or DISTRIBUTION
    distribution_total = _distribution_total(distribution_map)

    context.log(log_analysis)
    context.update_counters(analysis=log_analysis)

    # Récupérer tous les domaines et leurs noms
    domains = db.get_domains_by_certification(cert_id)
    all_domain_names = [name for (_, name) in domains]
    total_domains = len(domains)

    progress_map = {domain_id: DomainProgress(domain_id) for domain_id, _ in domains}
    total_questions_count = sum(progress.total_questions() for progress in progress_map.values())
    context.update_counters(totalDomains=total_domains, totalQuestions=total_questions_count)

    domain_descriptions = {
        item["id"]: item["descr"]
        for item in db.get_domains_description_by_certif(cert_id)
    }

    counters_lock = Lock()
    counters = {
        "domains_processed": 0,
        "total_questions": total_questions_count,
    }

    def _add_questions(amount: int) -> Tuple[int, int]:
        if amount <= 0:
            with counters_lock:
                return counters["domains_processed"], counters["total_questions"]
        with counters_lock:
            counters["total_questions"] += amount
            current_domains = counters["domains_processed"]
            current_total_questions = counters["total_questions"]
        context.update_counters(
            domainsProcessed=current_domains,
            totalQuestions=current_total_questions,
        )
        return current_domains, current_total_questions

    def _mark_domain_completed() -> Tuple[int, int]:
        with counters_lock:
            counters["domains_processed"] += 1
            current_domains = counters["domains_processed"]
            current_total_questions = counters["total_questions"]
        context.update_counters(
            domainsProcessed=current_domains,
            totalQuestions=current_total_questions,
        )
        return current_domains, current_total_questions

    max_workers = _env_int(
        "POPULATION_MAX_WORKERS",
        _default_parallelism(maximum=4),
        minimum=1,
        maximum=32,
    )
    if max_workers > 1:
        context.log(f"Traitement des domaines en parallèle avec {max_workers} worker(s).")

    def _process_domain(domain: Tuple[int, str]) -> None:
        domain_id, domain_name = domain
        context.wait_if_paused()
        context.log(f"[{domain_name}] Domain processing started.")
        progress = progress_map[domain_id]
        current_total = progress.total_questions()
        context.log(f"[{domain_name}] Initial question count: {current_total}")

        if apply_addition:
            context.log(
                f"[{domain_name}] Mode 'Appliquer en Addition' activé : ajout des quantités demandées."
            )
            for difficulty in DIFFICULTY_LEVELS:
                distribution = distribution_map.get(difficulty, {})
                if not distribution:
                    continue
                inserted = process_domain_by_difficulty(
                    context,
                    domain_id,
                    domain_name,
                    difficulty,
                    distribution,
                    provider_name,
                    cert_name,
                    analysis,
                    all_domain_names,
                    domain_descriptions,
                    progress=progress,
                    addition_mode=True,
                )
                if inserted:
                    _add_questions(inserted)

            final_total = progress.total_questions()
            current_domains, _ = _mark_domain_completed()
            context.log(
                f"[{domain_name}] Domain completed (mode addition): final total = {final_total} ({current_domains}/{total_domains})."
            )
            return

        if current_total >= distribution_total:
            current_domains, _ = _mark_domain_completed()
            context.log(
                f"[{domain_name}] Domain already complete (>= {distribution_total} questions). ({current_domains}/{total_domains})"
            )
            return

        context.log(
            f"[{domain_name}] Needs {distribution_total - current_total} additional questions to reach {distribution_total}."
        )

        # Traitement EASY si le domaine est vide
        if current_total == 0:
            context.wait_if_paused()
            context.log(f"[{domain_name}] Empty domain, using EASY distribution.")
            distribution = distribution_map.get("easy", {})
            inserted_easy = process_domain_by_difficulty(
                context,
                domain_id,
                domain_name,
                "easy",
                distribution,
                provider_name,
                cert_name,
                analysis,
                all_domain_names,
                domain_descriptions,
                progress=progress,
            )
            if inserted_easy:
                _add_questions(inserted_easy)

            current_total = progress.total_questions()
            context.log(f"[{domain_name}] Total after EASY: {current_total}")

        # Traitement MEDIUM si nécessaire
        if current_total < distribution_total:
            context.wait_if_paused()
            needed_total = distribution_total - current_total
            context.log(
                f"[{domain_name}] Needs {needed_total} additional questions via MEDIUM."
            )
            distribution = distribution_map.get("medium", {})
            inserted_medium = process_domain_by_difficulty(
                context,
                domain_id,
                domain_name,
                "medium",
                distribution,
                provider_name,
                cert_name,
                analysis,
                all_domain_names,
                domain_descriptions,
                progress=progress,
            )
            if inserted_medium:
                _add_questions(inserted_medium)
            current_total = progress.total_questions()
            context.log(f"[{domain_name}] Total after MEDIUM: {current_total}")

        # Traitement HARD si toujours nécessaire
        if current_total < distribution_total:
            context.wait_if_paused()
            needed_total = distribution_total - current_total
            context.log(
                f"[{domain_name}] Needs {needed_total} additional questions via HARD."
            )
            distribution = distribution_map.get("hard", {})
            inserted_hard = process_domain_by_difficulty(
                context,
                domain_id,
                domain_name,
                "hard",
                distribution,
                provider_name,
                cert_name,
                analysis,
                all_domain_names,
                domain_descriptions,
                progress=progress,
            )
            if inserted_hard:
                _add_questions(inserted_hard)
            current_total = progress.total_questions()
            context.log(f"[{domain_name}] Total after HARD: {current_total}")

        # Vérification finale : si le total reste inférieur à la distribution, le domaine est laissé tel quel.
        if current_total < distribution_total:
            context.log(
                f"[{domain_name}] Distribution completed with {current_total} questions (< {distribution_total})."
            )

        final_total = progress.total_questions()
        current_domains, _ = _mark_domain_completed()
        context.log(
            f"[{domain_name}] Domain completed: final total = {final_total} ({current_domains}/{total_domains})."
        )

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_process_domain, domain) for domain in domains]
        for future in as_completed(futures):
            future.result()

    context.log(
        f"Process finished: {counters['domains_processed']} domains processed out of {total_domains}."
    )


def _is_mcp_domain_eligible(total_questions: int) -> tuple[bool, str]:
    if total_questions >= MCP_POPULATE_MAX_QUESTIONS:
        return (
            False,
            f"Total questions ({total_questions}) >= {MCP_POPULATE_MAX_QUESTIONS}",
        )
    if total_questions >= MCP_POPULATE_MIN_QUESTIONS:
        return (
            False,
            f"Total questions ({total_questions}) >= {MCP_POPULATE_MIN_QUESTIONS}",
        )
    return True, ""


def run_population_mcp_questions(
    context: JobContext,
    provider_id: int,
    cert_id: int,
) -> None:
    """Generate questions via MCP using the fixed distribution for low-count domains."""

    providers = {pid: name for pid, name in db.get_providers()}
    provider_name = providers.get(provider_id)
    if not provider_name:
        message = f"Provider with id {provider_id} not found."
        context.log(message)
        raise ValueError(message)

    certifications = {cid: name for cid, name in db.get_certifications_by_provider(provider_id)}
    cert_name = certifications.get(cert_id)
    if not cert_name:
        message = f"Certification with id {cert_id} not found."
        context.log(message)
        raise ValueError(message)

    context.update_counters(
        analysis="",
        domainsProcessed=0,
        totalDomains=0,
        totalQuestions=0,
    )

    try:
        analysis_result = analyze_certif(provider_name, cert_name)
        analysis = {k: str(v).strip('"') for k, v in analysis_result.items()}
        log_analysis = f"Certification analysis: {analysis}"
    except Exception as exc:
        analysis = {}
        log_analysis = f"Certification analysis unavailable: {exc}"

    distribution_map = MCP_POPULATE_DISTRIBUTION
    distribution_total = _distribution_total(distribution_map)

    context.log(log_analysis)
    context.update_counters(analysis=log_analysis)
    context.log(
        "MCP population distribution loaded: "
        f"{distribution_total} question(s) per eligible domain."
    )

    domains = db.get_domains_by_certification(cert_id)
    all_domain_names = [name for (_, name) in domains]

    progress_map = {domain_id: DomainProgress(domain_id) for domain_id, _ in domains}
    domain_descriptions = {
        item["id"]: item["descr"]
        for item in db.get_domains_description_by_certif(cert_id)
    }

    eligible_domains = []
    for domain_id, domain_name in domains:
        total_questions = progress_map[domain_id].total_questions()
        eligible, reason = _is_mcp_domain_eligible(total_questions)
        if eligible:
            eligible_domains.append((domain_id, domain_name))
        else:
            context.log(f"[{domain_name}] Domain skipped: {reason}.")

    total_domains = len(eligible_domains)
    total_questions_count = sum(
        progress_map[domain_id].total_questions()
        for domain_id, _ in eligible_domains
    )
    context.update_counters(totalDomains=total_domains, totalQuestions=total_questions_count)

    if not eligible_domains:
        context.log("MCP population skipped: no eligible domains.")
        return

    counters_lock = Lock()
    counters = {
        "domains_processed": 0,
        "total_questions": total_questions_count,
    }

    def _add_questions(amount: int) -> Tuple[int, int]:
        if amount <= 0:
            with counters_lock:
                return counters["domains_processed"], counters["total_questions"]
        with counters_lock:
            counters["total_questions"] += amount
            current_domains = counters["domains_processed"]
            current_total_questions = counters["total_questions"]
        context.update_counters(
            domainsProcessed=current_domains,
            totalQuestions=current_total_questions,
        )
        return current_domains, current_total_questions

    def _mark_domain_completed() -> Tuple[int, int]:
        with counters_lock:
            counters["domains_processed"] += 1
            current_domains = counters["domains_processed"]
            current_total_questions = counters["total_questions"]
        context.update_counters(
            domainsProcessed=current_domains,
            totalQuestions=current_total_questions,
        )
        return current_domains, current_total_questions

    max_workers = _env_int(
        "POPULATION_MAX_WORKERS",
        _default_parallelism(maximum=4),
        minimum=1,
        maximum=32,
    )
    if max_workers > 1:
        context.log(f"Traitement des domaines en parallèle avec {max_workers} worker(s).")

    def _process_domain(domain: Tuple[int, str]) -> None:
        domain_id, domain_name = domain
        context.wait_if_paused()
        context.log(f"[{domain_name}] MCP domain processing started.")
        progress = progress_map[domain_id]
        current_total = progress.total_questions()
        context.log(
            f"[{domain_name}] Current question count: {current_total}. "
            f"Adding {distribution_total} question(s)."
        )

        for difficulty in DIFFICULTY_LEVELS:
            distribution = distribution_map.get(difficulty, {})
            if not distribution:
                continue
            inserted = process_domain_by_difficulty(
                context,
                domain_id,
                domain_name,
                difficulty,
                distribution,
                provider_name,
                cert_name,
                analysis,
                all_domain_names,
                domain_descriptions,
                progress=progress,
                addition_mode=True,
            )
            if inserted:
                _add_questions(inserted)

        final_total = progress.total_questions()
        current_domains, _ = _mark_domain_completed()
        context.log(
            f"[{domain_name}] MCP domain completed: final total = {final_total} "
            f"({current_domains}/{total_domains})."
        )

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_process_domain, domain) for domain in eligible_domains]
        for future in as_completed(futures):
            future.result()

    context.log(
        f"MCP population finished: {counters['domains_processed']} domains processed out of {total_domains}."
    )


@celery_app.task(bind=True, name="population.run")
def run_population_job(
    self,
    provider_id: int,
    cert_id: int,
    distribution: Optional[Dict[str, Dict[str, Dict[str, int]]]] = None,
    apply_addition: bool = False,
) -> None:
    """Celery task wrapper for :func:`run_population`."""

    job_id = self.request.id
    metadata = {"provider_id": provider_id, "cert_id": cert_id}
    if distribution:
        metadata["distribution"] = distribution
    if apply_addition:
        metadata["apply_addition"] = True
    context = JobContext(job_store, job_id)

    _ensure_job_marked_running(job_id, metadata)

    try:
        run_population(
            context,
            provider_id,
            cert_id,
            distribution=distribution,
            apply_addition=apply_addition,
        )
    except Exception as exc:  # pragma: no cover - propagated to Celery
        context.set_status("failed", error=str(exc))
        raise
    else:
        context.set_status("completed")


@celery_app.task(bind=True, name="mcp.populate.run")
def run_population_mcp_job(
    self,
    provider_id: int,
    cert_id: int,
) -> None:
    """Celery task wrapper for MCP population."""

    job_id = self.request.id
    metadata = {
        "provider_id": provider_id,
        "cert_id": cert_id,
        "distribution": MCP_POPULATE_DISTRIBUTION,
        "apply_addition": True,
        "domain_min_questions": MCP_POPULATE_MIN_QUESTIONS,
        "domain_max_questions": MCP_POPULATE_MAX_QUESTIONS,
    }
    context = JobContext(job_store, job_id)

    _ensure_job_marked_running(job_id, metadata)

    try:
        run_population_mcp_questions(context, provider_id, cert_id)
    except Exception as exc:  # pragma: no cover - propagated to Celery
        context.set_status("failed", error=str(exc))
        raise
    else:
        context.set_status("completed")


def _run_population_thread(
    job_id: str,
    provider_id: int,
    cert_id: int,
    distribution: Optional[Dict[str, Dict[str, Dict[str, int]]]] = None,
    *,
    apply_addition: bool = False,
) -> threading.Thread:
    """Run the population workflow in a local background thread.

    When the Celery broker is unavailable (for instance when Redis refuses
    new clients because the configured limit is reached) we still want to
    allow the user to launch the populate process.  This helper mimics the
    behaviour of :func:`run_population_job` but executes it within a daemon
    thread of the web process so that the HTTP request can return immediately.
    """

    metadata = {"provider_id": provider_id, "cert_id": cert_id}
    if distribution:
        metadata["distribution"] = distribution

    def _target() -> None:
        context = JobContext(job_store, job_id)
        _ensure_job_marked_running(job_id, metadata)

        try:
            run_population(
                context,
                provider_id,
                cert_id,
                distribution=distribution,
                apply_addition=apply_addition,
            )
        except Exception as exc:  # pragma: no cover - logged for diagnostics
            app.logger.exception(
                "Population job failed during local execution: job_id=%s", job_id
            )
            context.set_status("failed", error=str(exc))
        else:
            context.set_status("completed")

    thread = threading.Thread(
        target=_target, name=f"populate-{job_id}", daemon=True
    )
    thread.start()
    return thread


def _run_population_mcp_thread(
    job_id: str,
    provider_id: int,
    cert_id: int,
) -> threading.Thread:
    """Run the MCP population workflow in a local background thread."""

    metadata = {
        "provider_id": provider_id,
        "cert_id": cert_id,
        "distribution": MCP_POPULATE_DISTRIBUTION,
        "apply_addition": True,
        "domain_min_questions": MCP_POPULATE_MIN_QUESTIONS,
        "domain_max_questions": MCP_POPULATE_MAX_QUESTIONS,
    }

    def _target() -> None:
        context = JobContext(job_store, job_id)
        _ensure_job_marked_running(job_id, metadata)

        try:
            run_population_mcp_questions(context, provider_id, cert_id)
        except Exception as exc:  # pragma: no cover - logged for diagnostics
            app.logger.exception(
                "MCP population job failed during local execution: job_id=%s", job_id
            )
            context.set_status("failed", error=str(exc))
        else:
            context.set_status("completed")

    thread = threading.Thread(
        target=_target, name=f"mcp-populate-{job_id}", daemon=True
    )
    thread.start()
    return thread


def _start_population_locally(
    job_id: str,
    provider_id: int,
    cert_id: int,
    distribution: Optional[Dict[str, Dict[str, Dict[str, int]]]] = None,
    *,
    error: Exception | None = None,
    apply_addition: bool = False,
):
    """Execute the population workflow locally and return an HTTP response."""

    try:
        _run_population_thread(
            job_id,
            provider_id,
            cert_id,
            distribution=distribution,
            apply_addition=apply_addition,
        )
    except Exception:  # pragma: no cover - fallback may still fail
        failure_message = (
            "Impossible de démarrer le traitement : la file d'attente des tâches est indisponible."
        )
        if error is not None:
            failure_message += f" ({error})"
        set_cached_status(job_id, "failed", error=str(error) if error else failure_message)
        job_store.set_status(job_id, "failed", error=str(error) if error else failure_message)
        return (
            jsonify({"error": failure_message}),
            500,
        )

    if error is None:
        app.logger.info(
            "Population job %s running in local thread because the task queue is disabled.",
            job_id,
        )
    else:
        app.logger.warning(
            "Population job %s running in local thread because the task queue is unavailable.",
            job_id,
        )

    payload = {"status": "queued", "job_id": job_id, "mode": "local"}
    return jsonify(payload)


def _start_population_mcp_locally(
    job_id: str,
    provider_id: int,
    cert_id: int,
    *,
    error: Exception | None = None,
):
    """Execute the MCP population workflow locally and return an HTTP response."""

    try:
        _run_population_mcp_thread(job_id, provider_id, cert_id)
    except Exception:  # pragma: no cover - fallback may still fail
        failure_message = (
            "Impossible de démarrer le traitement MCP : la file d'attente des tâches est indisponible."
        )
        if error is not None:
            failure_message += f" ({error})"
        set_cached_status(job_id, "failed", error=str(error) if error else failure_message)
        job_store.set_status(job_id, "failed", error=str(error) if error else failure_message)
        return (
            jsonify({"error": failure_message}),
            500,
        )

    if error is None:
        app.logger.info(
            "MCP population job %s running in local thread because the task queue is disabled.",
            job_id,
        )
    else:
        app.logger.warning(
            "MCP population job %s running in local thread because the task queue is unavailable.",
            job_id,
        )

    payload = {"status": "queued", "job_id": job_id, "mode": "local"}
    return jsonify(payload)

def _ensure_job_marked_running(job_id: str, metadata: Dict[str, int]) -> None:
    set_cached_status(job_id, "running")
    try:
        job_store.set_status(job_id, "running")
        return
    except JobStoreError as exc:
        try:
            initialise_job(
                job_store,
                job_id=job_id,
                description="populate-certification",
                metadata=metadata,
            )
            job_store.set_status(job_id, "running")
            return
        except JobStoreError as retry_exc:
            app.logger.warning(
                "Job %s: impossible de persister l'état 'running' dans le magasin de jobs (%s).",
                job_id,
                retry_exc,
            )
            app.logger.debug(
                "Job %s: échec initial lors du passage en 'running': %s",
                job_id,
                exc,
            )

@app.route("/populate/process", methods=["POST"])
def populate_process():
    provider_id = int(request.form.get("provider_id"))
    cert_id = int(request.form.get("cert_id"))
    distribution_override = _normalise_distribution(request.form.get("distribution"))
    apply_addition = _is_truthy(request.form.get("apply_addition"))

    metadata = {"provider_id": provider_id, "cert_id": cert_id}
    if distribution_override:
        metadata["distribution"] = distribution_override
    if apply_addition:
        metadata["apply_addition"] = True

    job_id = initialise_job(
        job_store,
        job_id=uuid.uuid4().hex,
        description="populate-certification",
        metadata=metadata,
    )

    if _is_task_queue_disabled():
        return _start_population_locally(
            job_id,
            provider_id,
            cert_id,
            distribution=distribution_override,
            apply_addition=apply_addition,
        )

    try:
        run_population_job.apply_async(
            args=(provider_id, cert_id, distribution_override, apply_addition),
            task_id=job_id,
        )
    except QUEUE_EXCEPTIONS as exc:  # pragma: no cover - defensive, surfaced to client
        app.logger.exception(
            "Unable to enqueue population job: provider_id=%s cert_id=%s", provider_id, cert_id
        )
        _disable_task_queue(str(exc))
        return _start_population_locally(
            job_id,
            provider_id,
            cert_id,
            distribution=distribution_override,
            error=exc,
            apply_addition=apply_addition,
        )
    except Exception as exc:
        if getattr(celery_app.conf, "task_always_eager", False):
            app.logger.exception(
                "Population job failed during eager execution: provider_id=%s cert_id=%s",
                provider_id,
                cert_id,
            )
            try:
                status = job_store.get_status(job_id) or {}
            except JobStoreError:
                status = {}
            payload = {"status": status.get("status", "failed"), "job_id": job_id}
            error = status.get("error") or str(exc)
            if error:
                payload["error"] = error
            return jsonify(payload)
        raise

    return jsonify({"status": "queued", "job_id": job_id})


@app.route("/populate/status/<job_id>", methods=["GET"])
def populate_status(job_id):
    data, error_response, status = _load_job_status(job_id)
    if error_response is not None:
        return error_response, status
    return jsonify(data)


def process_domain_by_difficulty(
    context: JobContext,
    domain_id: int,
    domain_name: str,
    difficulty: str,
    distribution: Dict[str, Dict[str, int]],
    provider_name: str,
    cert_name: str,
    analysis: Dict[str, str],
    all_domain_names: List[str],
    domain_descriptions: Dict[int, str],
    *,
    progress: Optional[DomainProgress] = None,
    addition_mode: bool = False,
) -> int:
    """Generate and insert questions for a domain according to the distribution."""

    import json  # local import to avoid dependency at module import time

    total_inserted = 0

    for qtype, scenarios in distribution.items():
        for scenario_type, target_count in scenarios.items():
            # Determine practical and scenario_illustration_type parameters
            if scenario_type == "no":
                practical_val = "no"
                scenario_illu_val = "none"
            elif scenario_type == "scenario":
                practical_val = "scenario"
                candidates = [k for k, v in analysis.items() if v == '1']
                scenario_illu_val = random.choice(candidates) if candidates else 'none'
            elif scenario_type == "scenario-illustrated":
                practical_val = "scenario-illustrated"
                candidates = [k for k, v in analysis.items() if v == '1' and k != 'case']
                scenario_illu_val = random.choice(candidates) if candidates else 'none'
            else:
                practical_val = "no"
                scenario_illu_val = "none"

            if progress is not None:
                existing_count = progress.category_total(difficulty, qtype, scenario_type)
            else:
                existing_count = db.count_questions_in_category(domain_id, difficulty, qtype, scenario_type)
            context.log(
                f"[{domain_name} - {difficulty.upper()}] {qtype} with scenario '{scenario_type}' existing: "
                f"{existing_count} (target: {target_count})."
            )
            if addition_mode:
                needed = max(target_count, 0)
                if needed <= 0:
                    continue
                context.wait_if_paused()
                context.log(
                    f"[{domain_name} - {difficulty.upper()}] Adding {needed} questions for "
                    f"{qtype} with scenario '{scenario_type}' (mode addition)."
                )
            elif existing_count < target_count:
                context.wait_if_paused()
                needed = target_count - existing_count
                context.log(
                    f"[{domain_name} - {difficulty.upper()}] Needs {needed} questions for "
                    f"{qtype} with scenario '{scenario_type}'."
                )
            else:
                continue
            if practical_val != 'no':
                secondaries = pick_secondary_domains(all_domain_names, domain_name)
                context.log(
                    f"[{domain_name} - {difficulty.upper()}] Secondary domains: {secondaries}"
                )
                domain_arg = (
                    f"main domain :{domain_name}; includes context from domains: {', '.join(secondaries)}"
                    if secondaries
                    else domain_name
                )
            else:
                domain_arg = domain_name

            try:
                desc = domain_descriptions.get(domain_id, "")
                questions_data = generate_questions(
                    provider_name=provider_name,
                    certification=cert_name,
                    domain=domain_arg,
                    domain_descr=desc,
                    level=difficulty,
                    q_type=qtype,
                    practical=practical_val,
                    scenario_illustration_type=scenario_illu_val,
                    num_questions=needed,
                )
                time.sleep(API_REQUEST_DELAY)
            except Exception as exc:
                context.log(
                    f"[{domain_name} - {difficulty.upper()}] Generation error for {qtype} "
                    f"with scenario '{scenario_type}': {exc}"
                )
                continue

            for question in questions_data.get("questions", []):
                if practical_val == "scenario-illustrated" and question.get("diagram_descr"):
                    diagram_description = question.get("diagram_descr", "").strip()
                    try:
                        diag_type = question.get("diagram_type", "")
                        # diagram_data_str = render_diagram(provider_name, diagram_description, diag_type)
                        # diag_dict = json.loads(diagram_data_str)
                        # question["image"] = (
                        #     f'<img src="{diag_dict["imageUrl"]}" alt="Generated Diagram" '
                        #     f'width="75%" height="auto"><!-- {diag_dict["createEraserFileUrl"]} -->'
                        # )
                    except Exception as exc:  # pragma: no cover - log only
                        context.log(
                            f"[{domain_name} - {difficulty.upper()}] Diagram error for {qtype} "
                            f"with scenario '{scenario_type}' (desc: {diagram_description}, type: {diag_type}): {exc}"
                        )
                        question["image"] = ""

            try:
                stats = db.insert_questions(domain_id, questions_data, scenario_type)
                context.log(
                    f"[{domain_name} - {difficulty.upper()}] {needed} questions inserted for "
                    f"{qtype} with scenario '{scenario_type}'."
                )
                imported = 0
                if isinstance(stats, dict):
                    imported = int(stats.get("imported_questions", 0) or 0)
                if progress is not None and imported:
                    progress.record_insertion(difficulty, qtype, scenario_type, imported)
                total_inserted += imported
            except Exception as exc:
                context.log(
                    f"[{domain_name} - {difficulty.upper()}] Insert error for {qtype} "
                    f"with scenario '{scenario_type}': {exc}"
                )

    return total_inserted

@app.route("/populate/pause/<job_id>", methods=["POST"])
def pause_populate(job_id):
    if job_store.pause(job_id):
        mark_job_paused(job_id)
        return jsonify({"status": "paused"})
    return jsonify({"error": "unknown job id"}), 404


@app.route("/populate/resume/<job_id>", methods=["POST"])
def resume_populate(job_id):
    if job_store.resume(job_id):
        mark_job_resumed(job_id)
        return jsonify({"status": "resumed"})
    return jsonify({"error": "unknown job id"}), 404


def launch_gui():
    """Display a simple GUI to control the Flask web service.

    A password (configured via ``config.GUI_PASSWORD``) is required before
    accessing the controls.  Once authenticated, the interface offers buttons to
    start or stop the web service listening on port 5000.
    """

    import tkinter as tk
    from tkinter import messagebox
    from werkzeug.serving import make_server

    class ServerThread(threading.Thread):
        """Run the Flask application in a background thread."""

        def __init__(self):
            super().__init__(daemon=True)
            self.server = make_server("0.0.0.0", 5000, app)

        def run(self):
            self.server.serve_forever()

        def shutdown(self):
            self.server.shutdown()

    root = tk.Tk()
    root.title("ExbootGen Service")

    server_thread = None
    status_var = tk.StringVar(value="Stopped")

    def start_service():
        nonlocal server_thread
        if server_thread is None:
            server_thread = ServerThread()
            server_thread.start()
            status_var.set("Running")
        else:
            messagebox.showinfo("Info", "Service already running")

    def stop_service():
        nonlocal server_thread
        if server_thread:
            server_thread.shutdown()
            server_thread = None
            status_var.set("Stopped")
        else:
            messagebox.showinfo("Info", "Service not running")

    def authenticate():
        if password_var.get() == GUI_PASSWORD:
            login_frame.pack_forget()
            control_frame.pack(padx=10, pady=10)
        else:
            messagebox.showerror("Error", "Invalid password")

    login_frame = tk.Frame(root)
    tk.Label(login_frame, text="Password:").pack(side="left")
    password_var = tk.StringVar()
    tk.Entry(login_frame, textvariable=password_var, show="*").pack(side="left")
    tk.Button(login_frame, text="Login", command=authenticate).pack(side="left")
    login_frame.pack(padx=10, pady=10)

    control_frame = tk.Frame(root)
    tk.Label(control_frame, textvariable=status_var).pack()
    tk.Button(control_frame, text="Start Service", command=start_service).pack(fill="x")
    tk.Button(control_frame, text="Stop Service", command=stop_service).pack(fill="x")

    root.mainloop()


if __name__ == "__main__":
    launch_gui()
