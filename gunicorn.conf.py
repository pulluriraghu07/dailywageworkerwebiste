import os

bind = f"0.0.0.0:{os.environ.get('PORT', '10000')}"
# Single process with gthread keeps in-memory SSE brokers consistent while handling concurrent I/O & SSE streams
workers = int(os.environ.get('WEB_CONCURRENCY', '1') or '1')
worker_class = 'gthread'
threads = int(os.environ.get('GUNICORN_THREADS', '16') or '16')
timeout = int(os.environ.get('GUNICORN_TIMEOUT', '120') or '120')
keepalive = 5
max_requests = 1000
max_requests_jitter = 100
accesslog = '-'
errorlog = '-'
loglevel = os.environ.get('LOG_LEVEL', 'info').lower()
capture_output = True
