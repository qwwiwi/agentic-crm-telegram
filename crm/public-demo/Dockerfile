# Built from the folder crm/ (docker-compose.yml): the API, the screen and the page for agents.
# Alpine and ready wheels only: the image stays small and nothing is compiled.
# For the public demo only: app.public_demo_main does not start without CRM_PUBLIC_DEMO=true.
FROM python:3.12-alpine
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/api
COPY api/requirements.txt ./
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt && adduser -D -H -u 10001 crm
COPY api/app ./app
COPY ui /srv/ui
COPY public-demo/site /srv/demo
# A checkout made with a strict umask must stay readable for the user below.
RUN chmod -R a+rX /srv
USER 10001
# --no-proxy-headers: only the API itself reads X-Forwarded-For, and only from TRUSTED_PROXY_IPS.
# --limit-concurrency: the last line behind app.public_gate, connections that send nothing included.
CMD ["python", "-m", "uvicorn", "app.public_demo_main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--limit-concurrency", "256"]
