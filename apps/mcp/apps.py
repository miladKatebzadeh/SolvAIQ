import os
import sys
import threading

from django.apps import AppConfig


class McpConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.mcp'

    def ready(self):
        # Celery prefork children warm Laya on their first diagnostic task.
        if any(command in sys.argv for command in ('worker', 'beat', 'inspect', 'control')) or 'celery' in os.path.basename(sys.argv[0]):
            return
        if any(command in sys.argv for command in ('migrate', 'makemigrations', 'test', 'collect_telemetry', 'collectstatic', 'run_diagnostics_worker', 'queue_knowledge_index', 'prune_knowledge_vectors', 'validate_runtime', 'evaluate_rag', 'preview_signals', 'manage_ml_signals', 'correlate_signals', 'prioritize_incidents', 'analyze_blast_radius', 'evaluate_aiops')):
            return
        if 'runserver' in sys.argv and os.environ.get('RUN_MAIN') != 'true':
            return
        from apps.mcp.diagnostics import warmup_laya

        threading.Thread(target=warmup_laya, daemon=True, name='LayaWarmup').start()
