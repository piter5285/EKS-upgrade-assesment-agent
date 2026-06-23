FROM python:3.12-slim

# ── System packages + kubectl + gh CLI ───────────────────────────────────────
ARG TARGETARCH=amd64

RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        curl \
        ca-certificates \
        gnupg \
    && rm -rf /var/lib/apt/lists/*

# kubectl — pinned to latest stable at build time
RUN KUBECTL_VER=$(curl -sL https://dl.k8s.io/release/stable.txt) \
    && curl -sLo /usr/local/bin/kubectl \
       "https://dl.k8s.io/release/${KUBECTL_VER}/bin/linux/${TARGETARCH}/kubectl" \
    && chmod +x /usr/local/bin/kubectl

# gh CLI — via official apt source
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        | gpg --dearmor -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] \
        https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# ── Python dependencies ───────────────────────────────────────────────────────
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ── Agent source ──────────────────────────────────────────────────────────────
COPY agent.py .
COPY tools/ tools/

# ── Non-root user ─────────────────────────────────────────────────────────────
RUN useradd -m -u 1000 -s /bin/bash agent \
    && mkdir -p /home/agent/.kube /home/agent/.config/gh \
    && chown -R agent:agent /app /home/agent

USER agent

# ── Environment ───────────────────────────────────────────────────────────────
ENV PYTHONUNBUFFERED=1
ENV AWS_DEFAULT_REGION=us-east-1

# ── Runtime documentation ─────────────────────────────────────────────────────
# Required environment variables:
#   ANTHROPIC_API_KEY         Claude API key
#   AWS_ACCESS_KEY_ID         \
#   AWS_SECRET_ACCESS_KEY      > or mount ~/.aws as a volume (see below)
#   AWS_SESSION_TOKEN          / (optional, for assumed roles)
#   GH_TOKEN                  GitHub token for `gh pr create`
#
# Volumes to mount:
#   ~/.kube/config  → /home/agent/.kube/config   (kubeconfig for the target cluster)
#   <tf-dir>        → /terraform                 (Terraform code; use --terraform-dir /terraform)
#
# Build:
#   docker build -t eks-upgrade-agent .
#   # For ARM hosts (e.g. Apple Silicon):
#   docker build --build-arg TARGETARCH=arm64 -t eks-upgrade-agent .
#
# Run (assessment + PR):
#   docker run --rm \
#     -e ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY" \
#     -e AWS_ACCESS_KEY_ID="$AWS_ACCESS_KEY_ID" \
#     -e AWS_SECRET_ACCESS_KEY="$AWS_SECRET_ACCESS_KEY" \
#     -e AWS_SESSION_TOKEN="$AWS_SESSION_TOKEN" \
#     -e GH_TOKEN="$GH_TOKEN" \
#     -v "$HOME/.kube/config:/home/agent/.kube/config:ro" \
#     -v "$(pwd)/terraform:/terraform:rw" \
#     eks-upgrade-agent \
#     my-cluster --region eu-west-1 --target-version 1.33 --terraform-dir /terraform
#
# Run (assessment only, no PR):
#   docker run --rm \
#     -e ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY" \
#     -e AWS_ACCESS_KEY_ID="$AWS_ACCESS_KEY_ID" \
#     -e AWS_SECRET_ACCESS_KEY="$AWS_SECRET_ACCESS_KEY" \
#     -v "$HOME/.kube/config:/home/agent/.kube/config:ro" \
#     eks-upgrade-agent \
#     my-cluster --region eu-west-1

ENTRYPOINT ["python", "agent.py"]
