FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements-build.txt .
RUN python -m pip install --no-cache-dir -r requirements-build.txt

FROM base AS dependencies
RUN python -m venv --without-pip /opt/venv
COPY requirements.txt requirements-mcp.txt .
RUN python -m pip --python /opt/venv install --no-cache-dir --no-compile -r requirements.txt "flower>=2,<3"
ARG OPSHUB_INSTALL_MCP=0
RUN if [ "$OPSHUB_INSTALL_MCP" = "1" ]; then python -m pip --python /opt/venv install --no-cache-dir --no-compile -r requirements-mcp.txt; fi
COPY requirements-laya.txt deployments/celery/check_image.py ./
ARG OPSHUB_INSTALL_LAYA=0
RUN set -eu; case "$OPSHUB_INSTALL_LAYA" in \
      0) ;; \
      1) python -m pip --python /opt/venv install --no-cache-dir --no-compile --index-url https://download.pytorch.org/whl/cpu "torch>=2.6,<3" && \
         /opt/venv/bin/python -c 'import torch; print("torch==" + torch.__version__)' > /tmp/torch-constraint.txt && \
         python -m pip --python /opt/venv install --no-cache-dir --no-compile -c /tmp/torch-constraint.txt -r requirements-laya.txt ;; \
      *) echo "OPSHUB_INSTALL_LAYA must be 0 or 1" >&2; exit 1 ;; \
    esac && python -m pip --python /opt/venv check && /opt/venv/bin/python check_image.py "$OPSHUB_INSTALL_LAYA"

FROM base AS runtime
COPY --from=dependencies /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
RUN groupadd --gid 10001 opshub && useradd --uid 10001 --gid 10001 --create-home opshub
COPY --chown=10001:10001 . .
RUN gunicorn --version && OPSHUB_DJANGO_UI_ENABLED=0 python manage.py collectstatic --noinput
USER 10001:10001
EXPOSE 3000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:3000", "--workers", "2"]
