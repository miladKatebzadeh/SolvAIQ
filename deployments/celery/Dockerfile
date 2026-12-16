FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN groupadd --gid 10001 opshub && useradd --uid 10001 --gid 10001 --create-home opshub
COPY requirements.txt requirements-mcp.txt requirements-build.txt .
ARG OPSHUB_INSTALL_MCP=0
RUN python -m pip install --no-cache-dir -r requirements-build.txt \
    && python -m pip install --no-cache-dir -r requirements.txt "flower>=2,<3"
RUN if [ "$OPSHUB_INSTALL_MCP" = "1" ]; then python -m pip install --no-cache-dir -r requirements-mcp.txt; fi
COPY --chown=10001:10001 . .
RUN OPSHUB_DJANGO_UI_ENABLED=0 python manage.py collectstatic --noinput
USER 10001:10001
EXPOSE 3000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:3000", "--workers", "2"]
