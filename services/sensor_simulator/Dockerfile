FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY services/sensor_simulator/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY services/common/jsonlog.py services/sensor_simulator/simulator.py ./
RUN useradd --uid 1000 --create-home app && mkdir -p /runtime && chown app /runtime
USER app
CMD ["python", "simulator.py"]
