FROM python:3.12-slim

WORKDIR /app
COPY server.py /app/server.py
COPY dashboard.html /app/dashboard.html
RUN mkdir -p /data

ENV STATE_PATH=/data/state.json
EXPOSE 8080
CMD ["python", "server.py"]
