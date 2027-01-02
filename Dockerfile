FROM amazonlinux:2023 AS python

RUN dnf install -y --releasever=latest \
        python3.14 python3.14-pip awscli-2 shadow-utils \
    && dnf clean all \
    && /usr/bin/python3.14 -c 'import sys; assert sys.version_info[:2] == (3, 14)'

# Data Pipeline Monitor: one process, no Docker or systemd inside.
FROM python AS monitor
WORKDIR /app
COPY collector/requirements.txt ./
RUN /usr/bin/python3.14 -m venv /opt/monitor \
    && /opt/monitor/bin/pip install --no-cache-dir -r requirements.txt \
    && useradd --uid 10001 --user-group --no-create-home \
        --shell /sbin/nologin monitor \
    && install -d -m 0750 -o monitor -g monitor /data /access
COPY collector collector
COPY aws_access aws_access
COPY observations observations
COPY engine engine
COPY connectors connectors
COPY readers readers
COPY nodes nodes
COPY monitor monitor
COPY docs/ENGINE.md docs/NODES.md docs/
ENV PYTHONDONTWRITEBYTECODE=1
USER monitor
VOLUME /data /access
HEALTHCHECK --interval=15s --timeout=10s --start-period=2m --retries=3 \
    CMD ["/opt/monitor/bin/python", "-m", "monitor.status"]
ENTRYPOINT ["/opt/monitor/bin/python", "-m", "monitor"]
CMD ["run"]

# Everything below runs or tests the optional Hermes agent.
FROM python AS base

RUN dnf install -y --releasever=latest \
        docker systemd openssh-clients sudo tar gzip git \
        iptables util-linux \
    && dnf clean all

WORKDIR /opt/hermes-lab-source
COPY collector/requirements.txt /tmp/collector-requirements.txt
RUN /usr/bin/python3.14 -m venv /opt/hermes-lab-collector \
    && /opt/hermes-lab-collector/bin/pip install --no-cache-dir \
        -r /tmp/collector-requirements.txt

COPY collector collector
COPY aws_access aws_access
COPY observations observations
COPY incidents incidents
COPY monitor monitor
COPY legacy_monitor legacy_monitor
COPY investigator investigator
COPY tool_boundary tool_boundary
COPY pipeline pipeline
COPY evals evals
COPY deploy deploy
COPY engine engine
COPY connectors connectors
COPY readers readers
COPY nodes nodes

FROM base AS setup
ENV PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["/opt/hermes-lab-collector/bin/python", "-m", "investigator.runtime.local_config"]

FROM base AS test
COPY requirements.txt ./
RUN /usr/bin/python3.14 -m venv /opt/hermes-lab-test \
    && /opt/hermes-lab-test/bin/pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml ./
COPY tests tests
COPY docs/*.md docs/
COPY infra/pipelines infra/pipelines
ENV PATH="/opt/hermes-lab-test/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "unittest", "discover", "-s", ".", "-t", ".", "-v"]

FROM base AS runtime
COPY investigator/runtime/hermes-local-host.service /etc/systemd/system/
RUN useradd --uid 1000 --user-group --create-home ec2-user \
    && usermod -aG docker ec2-user \
    && groupadd --gid 1001 hermes-lab-executor \
    && useradd --system --uid 1001 --gid 1001 --no-create-home \
        --shell /sbin/nologin hermes-lab-executor \
    && systemctl mask systemd-udevd.service systemd-udevd-control.socket \
        systemd-udevd-kernel.socket getty.target console-getty.service \
        systemd-networkd.service systemd-networkd-wait-online.service \
        systemd-resolved.service \
    && systemctl enable docker.service hermes-local-host.service
ENV container=docker
STOPSIGNAL SIGRTMIN+3
ENTRYPOINT ["/bin/bash", "/opt/hermes-lab-source/investigator/runtime/container-init.sh"]
