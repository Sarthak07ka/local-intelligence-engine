# Test image for the frozen Apex Intelligence benchmark repository.
# Built locally from docker/apex-test/context staged from the frozen commit by
# scripts/build_apex_test_image.py. No secrets and no network are used at run time.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ENV DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs npm ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements.txt

WORKDIR /opt/apex
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY lie-test /usr/local/bin/lie-test
RUN chmod 0755 /usr/local/bin/lie-test

# Unprivileged uid 65534 runs the tests; /opt/apex/node_modules is readable.
USER 65534:65534
