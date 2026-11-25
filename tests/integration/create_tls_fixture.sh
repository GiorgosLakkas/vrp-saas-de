#!/usr/bin/env bash
# Disposable test certificate only. No public domain, DNS or CA provisioning.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077
mkdir -p .tls-fixture
openssl req -x509 -newkey rsa:2048 -nodes -days 2 \
  -keyout .tls-fixture/key.pem -out .tls-fixture/cert.pem \
  -subj "/CN=routepilot.test" -addext "subjectAltName=DNS:routepilot.test"
