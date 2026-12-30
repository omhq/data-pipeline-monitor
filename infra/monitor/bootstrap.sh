#!/bin/bash

set -euo pipefail

dnf install -y docker

cat > /etc/docker/daemon.json <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  }
}
EOF

systemctl enable --now docker
usermod -aG docker ec2-user
install -d -m 0755 -o ec2-user -g ec2-user /srv/data-pipeline-monitor
