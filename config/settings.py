from corsheaders.defaults import default_headers

import sys
from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parent.parent

TESTING = sys.argv[1:2] == ['test']
SECRET_KEY = os.getenv('DJANGO_SECRET_KEY', '').strip()
if TESTING or sys.argv[1:2] == ['collectstatic']:
    from secrets import token_urlsafe
    SECRET_KEY = SECRET_KEY or token_urlsafe(48)
if len(SECRET_KEY) < 32 or SECRET_KEY.startswith('REPLACE_'):
    raise RuntimeError('Configure a private DJANGO_SECRET_KEY of at least 32 characters.')
DEBUG = os.getenv('DJANGO_DEBUG', '0') == '1'
if DEBUG and os.getenv('OPSHUB_DEVELOPMENT') != '1':
    raise RuntimeError('Debug requires explicit OPSHUB_DEVELOPMENT=1.')
OPSHUB_HARDENED_RUNTIME = os.getenv('OPSHUB_HARDENED_RUNTIME', '0') == '1'
ALLOWED_HOSTS = [host.strip() for host in os.getenv('DJANGO_ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',') if host.strip()]

INSTALLED_APPS = [
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'rest_framework.authtoken',
    'corsheaders',
    'apps.core',
    'apps.dashboard',
    'apps.mcp',
    'apps.knowledge',
    'apps.audit',
    'apps.incidents.apps.IncidentsConfig',
    'apps.collector.apps.CollectorConfig',
]
MIDDLEWARE = [
    'config.workspace.RuntimeBoundary',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
]
ROOT_URLCONF = 'config.urls'
TEMPLATES = [{
    'BACKEND': 'django.template.backends.django.DjangoTemplates',
    'DIRS': [],
    'APP_DIRS': True,
    'OPTIONS': {
        'context_processors': [
            'django.template.context_processors.request',
            'django.contrib.auth.context_processors.auth',
            'django.contrib.messages.context_processors.messages',
            'apps.dashboard.context_processors.workflow',
        ]
    },
}]
WSGI_APPLICATION = 'config.wsgi.application'

if TESTING and os.getenv('OPSHUB_TEST_POSTGRES') != '1':
    DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': BASE_DIR / 'test.sqlite3'}}
else:
    DATABASES = {
        'default': {
            'ENGINE': os.getenv('DB_ENGINE', 'django.db.backends.postgresql'),
            'NAME': os.getenv('DB_NAME', 'devops_ai_db'),
            'USER': os.getenv('DB_USER', 'postgres'),
            'PASSWORD': os.getenv('DB_PASSWORD', ''),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '5432'),
        }
    }

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Opt in only after rotating previously exposed deployment credentials.
OPSHUB_DJANGO_UI_ENABLED = os.getenv('OPSHUB_DJANGO_UI_ENABLED', '0') == '1'
if OPSHUB_DJANGO_UI_ENABLED and (len(SECRET_KEY) < 32 or SECRET_KEY == 'dev-only-change-me'):
    raise RuntimeError('Set a strong, newly generated DJANGO_SECRET_KEY before enabling the UI.')
if OPSHUB_DJANGO_UI_ENABLED and not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
if OPSHUB_HARDENED_RUNTIME:
    if DEBUG:
        raise RuntimeError('Debug is forbidden in hardened deployments.')
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = 'same-origin'
    X_FRAME_OPTIONS = 'DENY'
    # Trusted TLS termination is configured outside Django. Never trust
    # X-Forwarded-Proto automatically from an arbitrary client.
LOGIN_URL = 'dashboard:login'
LOGIN_REDIRECT_URL = 'dashboard:index'
LOGOUT_REDIRECT_URL = 'dashboard:login'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOW_HEADERS = (*default_headers, "x-api-key")
CORS_ALLOWED_ORIGINS = [origin.strip() for origin in os.getenv('CORS_ALLOWED_ORIGINS', 'http://localhost:3000').split(',') if origin.strip()]
REST_FRAMEWORK = {
    'DEFAULT_THROTTLE_CLASSES': ['rest_framework.throttling.UserRateThrottle'],
    'DEFAULT_THROTTLE_RATES': {'user': '300/min'},
    'NUM_PROXIES': 0,
    'DEFAULT_PERMISSION_CLASSES': ['config.permissions.OptionalAPIKey'],
    'DEFAULT_AUTHENTICATION_CLASSES': ['rest_framework.authentication.SessionAuthentication'],
}


# SQL remains the source of truth for diagnostic jobs and reports. Celery is
# opt-in so existing installations can upgrade without changing process topology.
OPSHUB_DIAGNOSTIC_BACKEND = os.getenv('OPSHUB_DIAGNOSTIC_BACKEND', 'local').strip().lower()
if OPSHUB_DIAGNOSTIC_BACKEND not in ('local', 'celery'):
    raise RuntimeError('OPSHUB_DIAGNOSTIC_BACKEND must be local or celery.')

CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', 'redis://127.0.0.1:6379/0')
if OPSHUB_DIAGNOSTIC_BACKEND == 'celery':
    from urllib.parse import urlsplit
    broker = urlsplit(CELERY_BROKER_URL)
    if broker.scheme not in ('redis', 'rediss') or not broker.hostname:
        raise RuntimeError('Configure a Redis broker URL for Celery diagnostics.')
CELERY_TASK_SERIALIZER = 'json'
CELERY_ACCEPT_CONTENT = ['json']
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_STORE_ERRORS_EVEN_IF_IGNORED = False
CELERY_TASK_DEFAULT_QUEUE = 'opshub.maintenance'
CELERY_TASK_ROUTES = {
    'opshub.diagnostics.dispatch': {'queue': 'opshub.maintenance'},
    'opshub.diagnostics.run': {'queue': 'opshub.diagnostics'},
}
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_BROKER_CONNECTION_TIMEOUT = 5
CELERY_BROKER_TRANSPORT_OPTIONS = {
    'visibility_timeout': 900,
    'socket_connect_timeout': 5,
    'socket_timeout': 5,
    'retry_on_timeout': False,
}
CELERY_VISIBILITY_TIMEOUT = 900
CELERY_TASK_PUBLISH_RETRY = False
CELERY_ENABLE_UTC = True
CELERY_TIMEZONE = 'UTC'
CELERY_BEAT_MAX_LOOP_INTERVAL = 5
CELERY_BEAT_SCHEDULE = {
    'dispatch-persisted-diagnostics': {
        'task': 'opshub.diagnostics.dispatch',
        'schedule': 5.0,
        'options': {'queue': 'opshub.maintenance', 'expires': 15},
    },
} if OPSHUB_DIAGNOSTIC_BACKEND == 'celery' else {}


# Separate opt-in switches keep upgrades and rollback explicit.
OPSHUB_KNOWLEDGE_BACKEND = os.getenv('OPSHUB_KNOWLEDGE_BACKEND', 'local').strip().lower()
OPSHUB_COLLECTOR_BACKEND = os.getenv('OPSHUB_COLLECTOR_BACKEND', 'local').strip().lower()
for backend in (OPSHUB_KNOWLEDGE_BACKEND, OPSHUB_COLLECTOR_BACKEND):
    if backend not in ('local', 'celery'):
        raise RuntimeError('Knowledge and collector backends must be local or celery.')
if 'celery' in (OPSHUB_KNOWLEDGE_BACKEND, OPSHUB_COLLECTOR_BACKEND):
    from urllib.parse import urlsplit
    broker = urlsplit(CELERY_BROKER_URL)
    if broker.scheme not in ('redis', 'rediss') or not broker.hostname:
        raise RuntimeError('Configure a Redis broker URL.')
    if os.getenv('OPSHUB_WORKSPACE_ID'):
        raise RuntimeError('Celery knowledge/collector modes are not supported on hosted workspaces.')
if OPSHUB_COLLECTOR_BACKEND == 'celery' and DATABASES['default']['ENGINE'] != 'django.db.backends.postgresql' and not TESTING:
    raise RuntimeError('Celery telemetry collection requires PostgreSQL.')
CELERY_TASK_ROUTES.update({
    'opshub.knowledge.dispatch': {'queue': 'opshub.maintenance'},
    'opshub.knowledge.index': {'queue': 'opshub.knowledge'},
    'opshub.collector.cycle': {'queue': 'opshub.collector'},
})
if OPSHUB_KNOWLEDGE_BACKEND == 'celery':
    CELERY_BEAT_SCHEDULE['dispatch-knowledge-index'] = {
        'task': 'opshub.knowledge.dispatch', 'schedule': 5.0,
        'options': {'queue': 'opshub.maintenance', 'expires': 15},
    }
if OPSHUB_COLLECTOR_BACKEND == 'celery':
    CELERY_BEAT_SCHEDULE['collect-telemetry'] = {
        'task': 'opshub.collector.cycle', 'schedule': 5.0,
        'options': {'queue': 'opshub.collector', 'expires': 10},
    }


# Background PDF ingestion is opt-in and requires the existing knowledge queue.
OPSHUB_PDF_ASYNC = os.getenv('OPSHUB_PDF_ASYNC', '0') == '1'
if OPSHUB_PDF_ASYNC and (OPSHUB_KNOWLEDGE_BACKEND != 'celery' or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('Background PDF ingestion requires local Celery knowledge mode.')
CELERY_TASK_ROUTES.update({
    'opshub.pdf.dispatch': {'queue': 'opshub.maintenance'},
    'opshub.pdf.ingest': {'queue': 'opshub.pdf'},
})
if OPSHUB_PDF_ASYNC:
    CELERY_BEAT_SCHEDULE['dispatch-pdf-ingestion'] = {
        'task': 'opshub.pdf.dispatch', 'schedule': 5.0,
        'options': {'queue': 'opshub.maintenance', 'expires': 15},
    }
# Optional JSON-only presentation cache, not a session or authorization cache.
OPSHUB_TELEMETRY_CACHE_URL = os.getenv('OPSHUB_TELEMETRY_CACHE_URL', '').strip()
OPSHUB_TELEMETRY_CACHE_TTL = 5


# Manual, human-reviewed workflow. Enabling it blocks legacy tool execution.
OPSHUB_CONTROLLED_WORKFLOW_ENABLED = os.getenv('OPSHUB_CONTROLLED_WORKFLOW_ENABLED', '0') == '1'
if OPSHUB_CONTROLLED_WORKFLOW_ENABLED and os.getenv('OPSHUB_WORKSPACE_ID'):
    raise RuntimeError('Controlled workflow is currently restricted to local runtimes.')

if OPSHUB_CONTROLLED_WORKFLOW_ENABLED and OPSHUB_DIAGNOSTIC_BACKEND == 'celery':
    CELERY_TASK_ROUTES['opshub.workflow.verify'] = {'queue': 'opshub.maintenance'}
    CELERY_BEAT_SCHEDULE['verify-workflow-recovery'] = {
        'task': 'opshub.workflow.verify', 'schedule': 60.0,
        'options': {'queue': 'opshub.maintenance', 'expires': 50},
    }
    CELERY_TASK_ROUTES['opshub.workflow.expire'] = {'queue': 'opshub.maintenance'}
    CELERY_BEAT_SCHEDULE['expire-workflow-plans'] = {
        'task': 'opshub.workflow.expire', 'schedule': 60.0,
        'options': {'queue': 'opshub.maintenance', 'expires': 50},
    }

# Exact source/resource policy JSON. Unconfigured targets cannot be changed.
OPSHUB_WORKFLOW_POLICY = os.getenv('OPSHUB_WORKFLOW_POLICY', '{}')
OPSHUB_HEALING_POLICY_ENABLED = os.getenv('OPSHUB_HEALING_POLICY_ENABLED', '0') == '1'
OPSHUB_HEALING_POLICY = os.getenv('OPSHUB_HEALING_POLICY', '{}')
if OPSHUB_HEALING_POLICY_ENABLED and OPSHUB_CONTROLLED_WORKFLOW_ENABLED and OPSHUB_DIAGNOSTIC_BACKEND == 'celery':
    CELERY_TASK_ROUTES['opshub.workflow.healing_assess'] = {'queue': 'opshub.maintenance'}
    CELERY_BEAT_SCHEDULE['assess-healing-policy'] = {
        'task': 'opshub.workflow.healing_assess', 'schedule': 60.0,
        'options': {'queue': 'opshub.maintenance', 'expires': 50},
    }
OPSHUB_ISOLATED_CHECKS_ENABLED = os.getenv('OPSHUB_ISOLATED_CHECKS_ENABLED', '0') == '1'
OPSHUB_RECOVERY_VERIFICATION_ENABLED = os.getenv('OPSHUB_RECOVERY_VERIFICATION_ENABLED', '0') == '1'
OPSHUB_AGENTIC_FEEDBACK_ENABLED = os.getenv('OPSHUB_AGENTIC_FEEDBACK_ENABLED', '0') == '1'

# Optional standard MCP evidence, only for controlled local AI Lab jobs.
OPSHUB_DIAGNOSTIC_MCP_ENABLED = os.getenv('OPSHUB_DIAGNOSTIC_MCP_ENABLED', '0') == '1'
if OPSHUB_DIAGNOSTIC_MCP_ENABLED and (
        not OPSHUB_CONTROLLED_WORKFLOW_ENABLED or not OPSHUB_DJANGO_UI_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('MCP diagnostic evidence requires the local controlled Django workflow.')

# Opt-in bounded candidate-pool BM25 + reciprocal-rank fusion.
OPSHUB_RAG_BM25_ENABLED = os.getenv('OPSHUB_RAG_BM25_ENABLED', '0') == '1'

# PostgreSQL-native indexed candidate retrieval; BM25 remains the reranker.
OPSHUB_RAG_LEXICAL_INDEX_ENABLED = os.getenv('OPSHUB_RAG_LEXICAL_INDEX_ENABLED', '0') == '1'
if OPSHUB_RAG_LEXICAL_INDEX_ENABLED and (
        not OPSHUB_RAG_BM25_ENABLED or DATABASES['default']['ENGINE'] != 'django.db.backends.postgresql'
        or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('Indexed RAG requires local PostgreSQL and BM25.')

# Optional offline CPU cross-encoder, no model download on request.
OPSHUB_RAG_RERANK_ENABLED = os.getenv('OPSHUB_RAG_RERANK_ENABLED', '0') == '1'
OPSHUB_RAG_RERANK_MODEL_DIR = os.getenv('OPSHUB_RAG_RERANK_MODEL_DIR', '')
if OPSHUB_RAG_RERANK_ENABLED and (not OPSHUB_RAG_BM25_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID')
        or not OPSHUB_RAG_RERANK_MODEL_DIR):
    raise RuntimeError('RAG reranking requires local BM25 and a trusted model directory.')

# Optional bounded bilingual retrieval aliases, no LLM rewrite.
OPSHUB_RAG_QUERY_EXPANSION_ENABLED = os.getenv('OPSHUB_RAG_QUERY_EXPANSION_ENABLED', '0') == '1'
if OPSHUB_RAG_QUERY_EXPANSION_ENABLED and (not OPSHUB_RAG_BM25_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('RAG query expansion requires local BM25.')

# Optional SQL-verified neighboring runbook context after ranking.
OPSHUB_RAG_CONTEXTUAL_ENABLED = os.getenv('OPSHUB_RAG_CONTEXTUAL_ENABLED', '0') == '1'
if OPSHUB_RAG_CONTEXTUAL_ENABLED and (not OPSHUB_RAG_BM25_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('Contextual retrieval requires local BM25.')

# Historical, owner-scoped verified outcomes; never learn from model text.
OPSHUB_RAG_INCIDENT_MEMORY_ENABLED = os.getenv('OPSHUB_RAG_INCIDENT_MEMORY_ENABLED', '0') == '1'
if OPSHUB_RAG_INCIDENT_MEMORY_ENABLED and (not OPSHUB_CONTROLLED_WORKFLOW_ENABLED
        or not OPSHUB_DJANGO_UI_ENABLED or not OPSHUB_RECOVERY_VERIFICATION_ENABLED
        or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('Incident memory requires local controlled workflow and recovery verification.')

# Optional deployment-owned dependency graph for controlled incident diagnostics.
OPSHUB_RAG_GRAPH_ENABLED = os.getenv('OPSHUB_RAG_GRAPH_ENABLED', '0') == '1'
OPSHUB_RAG_GRAPH_JSON = os.getenv('OPSHUB_RAG_GRAPH_JSON', '')
if OPSHUB_RAG_GRAPH_ENABLED and (not OPSHUB_CONTROLLED_WORKFLOW_ENABLED
        or not OPSHUB_DJANGO_UI_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID') or not OPSHUB_RAG_GRAPH_JSON):
    raise RuntimeError('Graph retrieval requires local controlled workflow and graph configuration.')
OPSHUB_STATISTICAL_ANOMALY_ENABLED = os.getenv('OPSHUB_STATISTICAL_ANOMALY_ENABLED', '0') == '1'
OPSHUB_ISOLATION_FOREST_ENABLED = os.getenv('OPSHUB_ISOLATION_FOREST_ENABLED', '0') == '1'
OPSHUB_FORECAST_ENABLED = os.getenv('OPSHUB_FORECAST_ENABLED', '0') == '1'

OPSHUB_PREDICTIVE_ALERTS_ENABLED = os.getenv('OPSHUB_PREDICTIVE_ALERTS_ENABLED', '0') == '1'
OPSHUB_PREDICTIVE_LIMITS = {}
OPSHUB_PREDICTIVE_SECONDS = 60
if OPSHUB_PREDICTIVE_ALERTS_ENABLED:
    from apps.collector.predictive_alerts import parse_limits

    if not (OPSHUB_STATISTICAL_ANOMALY_ENABLED and OPSHUB_FORECAST_ENABLED):
        raise RuntimeError('Predictive alerts require statistical collection and forecasting')
    try:
        OPSHUB_PREDICTIVE_SECONDS = int(os.getenv('OPSHUB_PREDICTIVE_SECONDS', '60'))
        if not 1 <= OPSHUB_PREDICTIVE_SECONDS <= 3600:
            raise ValueError
        OPSHUB_PREDICTIVE_LIMITS = parse_limits(os.getenv('OPSHUB_PREDICTIVE_LIMITS_JSON', '{}'))
    except ValueError:
        raise RuntimeError('Check predictive alert limits and horizon (1..3600 seconds)') from None
OPSHUB_DRIFT_ENABLED = os.getenv('OPSHUB_DRIFT_ENABLED', '0') == '1'

# Explicit local operator workflow for ML advisories. Never auto-promote.
OPSHUB_ML_INCIDENT_ENABLED = os.getenv('OPSHUB_ML_INCIDENT_ENABLED', '0') == '1'
if OPSHUB_ML_INCIDENT_ENABLED and (not OPSHUB_CONTROLLED_WORKFLOW_ENABLED
        or not OPSHUB_DJANGO_UI_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('ML incident review requires local controlled workflow.')

# Optional read-only ML context for authorized incident-linked AI Lab jobs.
OPSHUB_ML_DIAGNOSTICS_ENABLED = os.getenv('OPSHUB_ML_DIAGNOSTICS_ENABLED', '0') == '1'
if OPSHUB_ML_DIAGNOSTICS_ENABLED and not OPSHUB_ML_INCIDENT_ENABLED:
    raise RuntimeError('ML diagnostics requires local controlled ML incident review.')

# Read-only downstream exposure based on declared topology.
OPSHUB_BLAST_RADIUS_ENABLED = os.getenv('OPSHUB_BLAST_RADIUS_ENABLED', '0') == '1'
if OPSHUB_BLAST_RADIUS_ENABLED and (not OPSHUB_RAG_GRAPH_ENABLED
        or not OPSHUB_CONTROLLED_WORKFLOW_ENABLED or not OPSHUB_DJANGO_UI_ENABLED
        or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('Blast radius requires local controlled workflow and declared graph.')

# Optional local authenticated intelligence console.
OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED = os.getenv('OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED', '0') == '1'
if OPSHUB_INTELLIGENCE_DASHBOARD_ENABLED and not OPSHUB_ML_INCIDENT_ENABLED:
    raise RuntimeError('Unified intelligence dashboard requires local controlled ML incident review.')


# Simulation-only remediation authorization foundation. No live executor exists.
OPSHUB_REMEDIATION_REHEARSAL_ENABLED = os.getenv('OPSHUB_REMEDIATION_REHEARSAL_ENABLED', '0') == '1'
OPSHUB_REMEDIATION_REHEARSAL_TARGETS = os.getenv('OPSHUB_REMEDIATION_REHEARSAL_TARGETS', '{}')
if OPSHUB_REMEDIATION_REHEARSAL_ENABLED and (not OPSHUB_CONTROLLED_WORKFLOW_ENABLED
        or not OPSHUB_DJANGO_UI_ENABLED or os.getenv('OPSHUB_WORKSPACE_ID')):
    raise RuntimeError('Remediation rehearsal requires the local controlled workflow.')


# Separate read-only Docker inspection proxy; no live mutation transport.
OPSHUB_REMEDIATION_PREFLIGHT_ENABLED = os.getenv('OPSHUB_REMEDIATION_PREFLIGHT_ENABLED', '0') == '1'
OPSHUB_REMEDIATION_PREFLIGHT_URL = os.getenv('OPSHUB_REMEDIATION_PREFLIGHT_URL', '')
OPSHUB_REMEDIATION_PREFLIGHT_TOKEN = os.getenv('OPSHUB_REMEDIATION_PREFLIGHT_TOKEN', '')
OPSHUB_REMEDIATION_PREFLIGHT_CA_FILE = os.getenv('OPSHUB_REMEDIATION_PREFLIGHT_CA_FILE', '')
if OPSHUB_REMEDIATION_PREFLIGHT_ENABLED and not OPSHUB_REMEDIATION_REHEARSAL_ENABLED:
    raise RuntimeError('Live preflight requires local controlled rehearsal.')


# Live requests are disabled by default and require an independently deployed
# restrictive gateway. No general Docker mutation transport is available here.
OPSHUB_REMEDIATION_EXECUTION_ENABLED = os.getenv('OPSHUB_REMEDIATION_EXECUTION_ENABLED', '0') == '1'
OPSHUB_REMEDIATION_GATEWAY_URL = os.getenv('OPSHUB_REMEDIATION_GATEWAY_URL', '')
OPSHUB_REMEDIATION_GATEWAY_TOKEN = os.getenv('OPSHUB_REMEDIATION_GATEWAY_TOKEN', '')
OPSHUB_REMEDIATION_GATEWAY_CA_FILE = os.getenv('OPSHUB_REMEDIATION_GATEWAY_CA_FILE', '')
OPSHUB_REMEDIATION_STOP_READ_TOKEN = os.getenv('OPSHUB_REMEDIATION_STOP_READ_TOKEN', '')
OPSHUB_CONFIG_ROLLBACK_ENABLED = os.getenv('OPSHUB_CONFIG_ROLLBACK_ENABLED', '0') == '1'
OPSHUB_CONFIG_ROLLBACK_ENVIRONMENT = os.getenv('OPSHUB_CONFIG_ROLLBACK_ENVIRONMENT', '')
if OPSHUB_REMEDIATION_EXECUTION_ENABLED and (not OPSHUB_REMEDIATION_PREFLIGHT_ENABLED
        or not OPSHUB_RECOVERY_VERIFICATION_ENABLED):
    raise RuntimeError('Live dispatch requires preflight and controlled recovery verification.')
