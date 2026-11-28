FROM debian:bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 \
        ca-certificates \
        curl \
        tar \
        hostapd \
        dnsmasq \
        iptables \
        iproute2 \
        iw \
        rfkill \
        wireless-regdb \
        openssh-client \
        procps \
        util-linux \
    && rm -rf /var/lib/apt/lists/*

ARG SING_BOX_VERSION=1.12.25
ARG TARGETARCH
RUN curl -fsSL -o /tmp/sb.tgz \
        "https://github.com/SagerNet/sing-box/releases/download/v${SING_BOX_VERSION}/sing-box-${SING_BOX_VERSION}-linux-${TARGETARCH}.tar.gz" \
    && tar -xzf /tmp/sb.tgz -C /tmp \
    && install -m 755 "/tmp/sing-box-${SING_BOX_VERSION}-linux-${TARGETARCH}/sing-box" /usr/local/bin/sing-box \
    && rm -rf /tmp/sb.tgz /tmp/sing-box-*

COPY gateway/entrypoint.py /usr/local/bin/gateway.py

ENTRYPOINT ["python3", "/usr/local/bin/gateway.py"]
