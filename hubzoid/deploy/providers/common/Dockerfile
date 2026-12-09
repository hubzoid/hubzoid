# This hub as an image: the released Hubzoid image with the hub's files.
# Written by `hubzoid deploy init {{provider}}` (Hubzoid {{version}}).
# The hub's files come from Git and are only read; everything the hub writes
# goes to the durable volume at /data. The folder keeps the hub's name:
# access grants, secret references and backups name the hub by it.
FROM {{image}}
COPY . /hubs/{{hub}}
WORKDIR /hubs/{{hub}}
ENV HUBZOID_DATA_DIR=/data
# The base image's user and health check, stated here too: the hub's files stay
# root's and are only read; the hub runs as `hubzoid`.
USER hubzoid
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','3080'),timeout=4)"
CMD ["run", "/hubs/{{hub}}"]
