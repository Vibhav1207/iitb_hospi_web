import os
bind = "127.0.0.1:8000"
workers = int(os.getenv("GUNICORN_WORKERS", "1"))
if workers != 1:
    raise RuntimeError("AWS event profile requires exactly one worker: embedded dispatch and auth state")
worker_class = "gthread"
threads = int(os.getenv("GUNICORN_THREADS", "4"))
if not 1 <= threads <= 8:
    raise RuntimeError("Review pool and Sheets contention before exceeding eight threads")
preload_app = False
reload = False
timeout = 120
graceful_timeout = 120
keepalive = 5
max_requests = 0
accesslog = "-"
errorlog = "-"
# Omit query strings and Authorization/cookies from access logs.
access_log_format = '%(h)s %(m)s %(U)s %(s)s %(L)s'
capture_output = True
forwarded_allow_ips = "127.0.0.1"
control_socket_disable = True
