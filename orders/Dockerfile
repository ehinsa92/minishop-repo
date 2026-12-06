FROM python:3.11-slim

WORKDIR /app

# install packages first so this layer is cached between code changes
COPY orders/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ common/
COPY orders/ .

EXPOSE 5003
# access log: one line per request (time, client, request, status, ms) to stdout
CMD ["gunicorn", "-w", "2", "-b", "0.0.0.0:5003", \
     "--access-logfile", "-", "--access-logformat", "%(t)s %(h)s \"%(r)s\" %(s)s %(M)sms", \
     "app:app"]
