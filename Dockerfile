FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /srv/snapp-maps-mcp

COPY . .
RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 appuser

USER appuser
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import json, os, urllib.request; response=urllib.request.urlopen('http://127.0.0.1:'+os.getenv('PORT','8000')+'/health', timeout=3); assert json.load(response)['status']=='ok'"

CMD ["sh", "-c", "python -m uvicorn v6.app:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
