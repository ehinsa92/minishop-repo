FROM python:3.11-slim

WORKDIR /app

COPY notifier/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ common/
COPY notifier/ .

EXPOSE 5004
# One worker with threads: websocket sessions live in this one process's
# memory, so there must never be more than one.
CMD ["gunicorn", "-k", "gthread", "--threads", "50", "-w", "1", "-b", "0.0.0.0:5004", \
     "--access-logfile", "-", "--access-logformat", "%(t)s %(h)s \"%(r)s\" %(s)s %(M)sms", \
     "app:app"]
