FROM python:3.12-slim
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends git npm socat ca-certificates && rm -rf /var/lib/apt/lists/*
RUN case "$TARGETARCH" in arm64) arch=arm64; hash='CtIXduWiXm0+Nx1W2KAb0dtgs7WFm5acm8Je/eVqLbVqLIqmRCGZh9kMlGo66Uq+55SudhPpwjSTIeFBe/cmzw==';; amd64) arch=x64; hash='QLkH+KleMFfkEZpVojdhbJkjSKpVi01CHu43KM8aeQ/prbp+6q1184cs061kFRdpSVI94xnKG85+iVfXAj0L8Q==';; *) exit 1;; esac && \
    python -c 'import sys,urllib.request,hashlib,base64; p=urllib.request.urlopen("https://registry.npmjs.org/@openai/codex/-/codex-0.174.0-linux-"+sys.argv[1]+".tgz").read(); assert base64.b64encode(hashlib.sha512(p).digest()).decode()==sys.argv[2];open("/tmp/codex.tgz","wb").write(p)' "$arch" "$hash" && \
    mkdir -p /opt/codex && tar xzf /tmp/codex.tgz -C /opt/codex && rm /tmp/codex.tgz && \
    ln -s "$(find /opt/codex -type f -name codex | head -1)" /usr/local/bin/codex && codex --version
COPY *.py /opt/lens-worker/
WORKDIR /work
