FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd -g 10001 station \
    && useradd -u 10001 -g 10001 -m -s /usr/sbin/nologin station

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY AGENTS.md guard.py rag.py mcp_notes_server.py app.py /app/
RUN chown -R 10001:10001 /app

USER 10001:10001
EXPOSE 8787
CMD ["python3", "/app/app.py"]
