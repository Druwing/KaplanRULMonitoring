FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY services/integrations/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY services/common/jsonlog.py services/integrations/app.py ./
# Mesmo código implantado na AWS Lambda (usado no modo local).
COPY aws/lambda_function.py ./aws/lambda_function.py
RUN useradd --uid 1000 --create-home app && mkdir -p /runtime && chown app /runtime
USER app
EXPOSE 8001
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8001/health', timeout=4)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8001"]
