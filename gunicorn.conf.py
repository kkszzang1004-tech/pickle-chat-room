# Render free instance settings for the chat room.
#
# timeout: a phone on a weak signal can take well over gunicorn's 30s default to
#          finish uploading a 20MB video; the worker must not be killed mid-upload.
# threads: the 2s poll of every participant and an upload must not block each other
#          while a file is streaming in.
workers = 1
threads = 4
timeout = 180
graceful_timeout = 40
keepalive = 5
