# Installs a released pseudogate from PyPI, not this checkout, so the image holds what
# `pip install pseudogate` gives. Build with --build-arg PSEUDOGATE_VERSION=0.4.0 for one
# version; the default takes the newest.
FROM python:3.12-slim

ARG PSEUDOGATE_VERSION=

# Every extra that names a database is installed, found in the released package's own
# metadata, so a database added later needs no change here. presidio and phi are not
# databases and stay out: phi pulls in torch.
RUN set -eu; \
    spec=pseudogate${PSEUDOGATE_VERSION:+==$PSEUDOGATE_VERSION}; \
    pip install --no-cache-dir "$spec"; \
    extras=$(python -c "from importlib.metadata import metadata; print(','.join(e for e in metadata('pseudogate').get_all('Provides-Extra') if e not in ('presidio', 'phi')))"); \
    pip install --no-cache-dir "pseudogate[$extras]${PSEUDOGATE_VERSION:+==$PSEUDOGATE_VERSION}"; \
    useradd --create-home --uid 10001 pseudogate

USER pseudogate
WORKDIR /home/pseudogate

# Stdio by default. `serve-http` and `serve-pg` are commands to the image; both listen on
# 127.0.0.1 unless --host 0.0.0.0 is given. No key or password is set here: pass them with
# -e or --env-file at run time.
ENTRYPOINT ["pseudogate"]
