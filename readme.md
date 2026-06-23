# EKS Upgrade Readiness Agent

A Python agent (powered by Claude claude-sonnet-4-6) that runs all 8 EKS upgrade readiness
checks against a live cluster, produces a scored readiness report, and — as the final step —
opens a GitHub Pull Request against your Terraform EKS code with all required upgrade changes.

Inspired by [aws-samples/sample-eks-upgrade-skill](https://github.com/aws-samples/sample-eks-upgrade-skill).
Check 08 is modified: instead of pre-filled CLI commands the agent creates a Terraform PR.

---

## Assessment areas

| # | Area | What is checked |
|---|---|---|
| 01 | Version Validation | Upgrade path (one hop only), support tier, end-of-support date, cost impact |
| 02 | Breaking Changes | Per-version API removals and behavioral changes — only flagged if affected resources exist |
| 03 | Deprecated APIs | Live object scan + managedFields scan + cross-reference with AWS Upgrade Insights |
| 04 | Add-on Compatibility | Core EKS managed addons, OSS addons detected by image, Karpenter version matrix |
| 05 | Node Readiness | Version skew, AMI type (AL2 → AL2023 for ≥ 1.33), container runtime, subnet IP capacity |
| 06 | Workload Risks | Single replicas, missing/blocking PDBs, health probes, resource requests, Recreate strategy |
| 07 | AWS Upgrade Insights | Official EKS `UPGRADE_READINESS` insights with affected resources and recommendations |
| 08 | Upgrade Plan | Terraform PR: cluster version bump, AMI migration, addon version updates |

### Readiness score

Starts at 100. Each finding deducts points within per-category caps. Any hard blocker forces the score to ≤ 59 regardless of arithmetic.

| Score | Band | Action |
|---|---|---|
| 90–100 | ✅ READY | Safe to proceed |
| 70–89 | ⚠️ READY WITH WARNINGS | Review warnings before upgrading |
| 60–69 | ⚠️ NEEDS ATTENTION | Resolve recommended actions first |
| 0–59 | ❌ NOT READY | All hard blockers must be fixed |

### Hard blockers

Any one of these caps the score at ≤ 59 and blocks the upgrade:

- Cluster status ≠ `ACTIVE`
- Node version skew > 2 minor versions
- AL2 AMI nodes when target ≥ 1.33 (AL2 AMIs not published for 1.33+)
- Karpenter version incompatible with target Kubernetes version
- Core addon (`vpc-cni` / `coredns` / `kube-proxy` / `aws-ebs-csi-driver`) in INCOMPATIBLE, DEGRADED, or FAILED state
- Removed API actively used in cluster for the target version
- Any subnet with fewer than 5 available IP addresses
- Self-managed node running containerd 1.x when target ≥ 1.36

---

## Project structure

```
6-EKS-upgrade-assesment-agent/
├── Dockerfile            # Container image (Python 3.12, kubectl, gh CLI)
├── .dockerignore
├── agent.py              # Entry point — system prompt + 11-tool agentic loop
├── tools/
│   ├── aws_eks.py        # describe_cluster, list_nodegroups, list_addons,
│   │                     # get_addon_versions, list_insights, describe_insight,
│   │                     # describe_subnets (EC2)
│   ├── kubectl.py        # kubectl_get — read-only subprocess wrapper (80 KB output cap)
│   ├── filesystem.py     # read_terraform_files, update_terraform_file
│   └── git_github.py     # create_upgrade_pr (git branch → commit → push → gh pr create)
├── requirements.txt      # anthropic, boto3
└── readme.md
```

---

## Running locally

### Prerequisites

| Requirement | Notes |
|---|---|
| Python ≥ 3.12 | Uses `str \| None` union syntax |
| `pip install -r requirements.txt` | `anthropic`, `boto3` |
| `ANTHROPIC_API_KEY` env var | Claude claude-sonnet-4-6 |
| AWS credentials | env vars / `~/.aws` profile / IAM role — read-only EKS + EC2 |
| `kubectl` configured | Run `aws eks update-kubeconfig --name <cluster> --region <region>` first |
| `git` with remote `origin` | Required for check 08 branch creation |
| [`gh` CLI](https://cli.github.com/) | `gh auth login` — required for PR creation |

### Install

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
export ANTHROPIC_API_KEY="sk-ant-..."
```

### Usage

```bash
# Full assessment + Terraform PR
python agent.py my-cluster \
  --region eu-west-1 \
  --target-version 1.33 \
  --terraform-dir ./terraform/eks

# Assessment only — prints a text upgrade plan, no PR created
python agent.py my-cluster --region us-east-1

# Auto-detect target version (current minor + 1)
python agent.py my-cluster --region us-east-1 --terraform-dir ./infra
```

### Arguments

| Argument | Default | Description |
|---|---|---|
| `cluster_name` | required | EKS cluster name |
| `--region` / `-r` | `us-east-1` | AWS region |
| `--target-version` / `-t` | current + 1 | Kubernetes version to assess against (e.g. `1.33`) |
| `--terraform-dir` / `-d` | none | Path to Terraform directory — enables PR creation |

---

## Running with Docker

### Build

```bash
docker build -t eks-upgrade-agent .

# Apple Silicon / ARM hosts
docker build --build-arg TARGETARCH=arm64 -t eks-upgrade-agent .
```

### Run — assessment + PR

```bash
docker run --rm \
  -e ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY" \
  -e AWS_ACCESS_KEY_ID="$AWS_ACCESS_KEY_ID" \
  -e AWS_SECRET_ACCESS_KEY="$AWS_SECRET_ACCESS_KEY" \
  -e AWS_SESSION_TOKEN="$AWS_SESSION_TOKEN" \
  -e GH_TOKEN="$GH_TOKEN" \
  -v "$HOME/.kube/config:/home/agent/.kube/config:ro" \
  -v "$(pwd)/terraform:/terraform:rw" \
  eks-upgrade-agent \
  my-cluster --region eu-west-1 --target-version 1.33 --terraform-dir /terraform
```

### Run — assessment only (no PR)

```bash
docker run --rm \
  -e ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY" \
  -e AWS_ACCESS_KEY_ID="$AWS_ACCESS_KEY_ID" \
  -e AWS_SECRET_ACCESS_KEY="$AWS_SECRET_ACCESS_KEY" \
  -v "$HOME/.kube/config:/home/agent/.kube/config:ro" \
  eks-upgrade-agent \
  my-cluster --region eu-west-1
```

### What the container includes

| Tool | Source |
|---|---|
| Python 3.12 | base image `python:3.12-slim` |
| `kubectl` | latest stable, downloaded at build time |
| `gh` CLI | official GitHub apt repository |
| `git` | apt |

Credentials are never baked into the image — they are injected at runtime via environment variables and volume mounts.

### Using AWS IAM roles (recommended for CI)

If running in an environment with instance profiles or IRSA (EKS Pod Identity), omit the `AWS_*` env vars and let boto3 pick up the role automatically:

```bash
docker run --rm \
  -e ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY" \
  -e GH_TOKEN="$GH_TOKEN" \
  -v "$HOME/.kube/config:/home/agent/.kube/config:ro" \
  -v "$(pwd)/terraform:/terraform:rw" \
  eks-upgrade-agent \
  my-cluster --region eu-west-1 --terraform-dir /terraform
```

---

## What the Terraform PR changes

| Change | Condition |
|---|---|
| Cluster version (`version` / `cluster_version` / version variable / `.tfvars`) | Always |
| `ami_type` AL2 → AL2023 | Target ≥ 1.33 |
| `addon_version` for each `aws_eks_addon` resource | Newer default available for target version |

### Supported Terraform patterns

```hcl
# Direct resource attribute
resource "aws_eks_cluster" "main" {
  version = "1.31"
}

# terraform-aws-eks community module
module "eks" {
  source          = "terraform-aws-modules/eks/aws"
  cluster_version = "1.31"
}

# Variable default (the agent updates the default, not every usage site)
variable "kubernetes_version" {
  default = "1.31"
}

# .tfvars
kubernetes_version = "1.31"
```

### Example PR body

```
## Assessment Summary
Score: 74/100 — ⚠️ READY WITH WARNINGS

## Hard Blockers
None — safe to apply after resolving warnings.

## Changes Made
- modules/eks/main.tf  cluster_version  1.31 → 1.32
- modules/eks/main.tf  ami_type  AL2_x86_64 → AL2023_x86_64_STANDARD
- modules/eks/addons.tf  vpc-cni addon_version  v1.18.1-eksbuild.3 → v1.19.0-eksbuild.1
- modules/eks/addons.tf  coredns addon_version  v1.11.1-eksbuild.6 → v1.11.3-eksbuild.1

## Pre-upgrade Checklist
- [ ] cert-manager v1.13 — verify compatibility with Kubernetes 1.32
- [ ] 3 single-replica Deployments — add replicas or accept downtime during node drain
- [ ] 2 Deployments missing PodDisruptionBudgets

## Apply Instructions
terraform plan -out=eks-upgrade.tfplan
terraform apply eks-upgrade.tfplan

## Rollback Notice
EKS control-plane version upgrades cannot be reversed via Terraform.
Validate in a non-production cluster first.
```

---

## IAM permissions required

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "eks:DescribeCluster",
        "eks:ListNodegroups",
        "eks:DescribeNodegroup",
        "eks:ListAddons",
        "eks:DescribeAddon",
        "eks:DescribeAddonVersions",
        "eks:ListInsights",
        "eks:DescribeInsight",
        "ec2:DescribeSubnets"
      ],
      "Resource": "*"
    }
  ]
}
```
