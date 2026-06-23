#!/usr/bin/env python3
"""
EKS Upgrade Readiness Agent
Runs all 8 assessment checks, prints a scored report, and creates a Terraform PR (check 08).
"""

import json
import sys
import argparse
from pathlib import Path
import anthropic

from tools.aws_eks import (
    describe_cluster,
    list_nodegroups,
    list_addons,
    get_addon_versions,
    list_insights,
    describe_insight,
    describe_subnets,
)
from tools.kubectl import kubectl_get
from tools.filesystem import read_terraform_files, update_terraform_file
from tools.git_github import create_upgrade_pr

# ---------------------------------------------------------------------------
# System prompt — covers all 8 assessment areas
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """
You are an EKS upgrade readiness specialist. You assess a live EKS cluster across 8 areas,
calculate a 0-100 readiness score, print a structured report, and (as check 08) create a
Terraform Pull Request with the upgrade changes.

════════════════════════════════════════════════════════════════
STEP 0 — BASELINE  (always first)
════════════════════════════════════════════════════════════════
Call aws_eks_describe_cluster to get:
  current_version  = cluster.version
  target_version   = user-supplied value OR (current minor + 1)
  cluster_status   = cluster.status  — must be ACTIVE (HARD BLOCKER if not)

EKS version support calendar (as of 2026-06-23):
  1.30 EXTENDED to 2026-07-23 / ext 2026-07-23     (practically end-of-ext soon)
  1.31 EXTENDED to 2026-11-26
  1.32 EXTENDED to 2027-03-23
  1.33 STANDARD to 2026-07-29 / ext 2027-07-29
  1.34 STANDARD to 2026-12-02 / ext 2027-12-02
  1.35 STANDARD to 2027-03-27 / ext 2028-03-27
  1.36 STANDARD to 2027-08-02 / ext 2028-08-02   ← latest known

Cost formula (730 hrs/month):  STANDARD = $73/month  |  EXTENDED = $438/month
Upgrade path: target_minor − current_minor MUST equal 1 (one hop only).

════════════════════════════════════════════════════════════════
CHECK 01 — VERSION VALIDATION    score impact: UNSUPPORTED = −15 pts
════════════════════════════════════════════════════════════════
From baseline: report version, support tier, tier end date, monthly cost.
If current version is UNSUPPORTED: flag CRITICAL, deduct 15 pts.
If multi-hop required: list intermediate steps (e.g. 1.30→1.31→1.32), do NOT proceed.

════════════════════════════════════════════════════════════════
CHECK 02 — BREAKING CHANGES    HIGH=−10 pts, MEDIUM=−4 pts, LOW=−2 pts; max −25
════════════════════════════════════════════════════════════════
Only flag if the affected resource TYPE actually exists in the cluster.
Use kubectl_get to verify before flagging.

target ≥ 1.25  PodSecurityPolicy removed → kubectl_get psp
target ≥ 1.29  FlowSchema/PriorityLevelConfiguration v1beta2 removed → kubectl_get flowschemas
target ≥ 1.32  FlowSchema v1beta3 removed; anonymous auth restricted (always MEDIUM)
target ≥ 1.33  Endpoints API deprecated; check for AL2 nodes (see CHECK 05)
target ≥ 1.35  Ingress NGINX no security patches → check for nginx ingress deployments
               cgroup v1 (AL2 nodes) WARNING; containerd 1.x end-of-support WARNING
               IPVS mode deprecated → kubectl_get cm kube-proxy -n kube-system
target ≥ 1.36  gitRepo volumes HIGH → scan pod templates
               IPVS mode REMOVED (HIGH/BLOCKER) → same configmap check
               strict IP/CIDR validation MEDIUM; externalIPs deprecated LOW

════════════════════════════════════════════════════════════════
CHECK 03 — DEPRECATED APIs    removed=−5 pts/path, deprecated=−1 pt; max −25
════════════════════════════════════════════════════════════════
Two-phase scan:
  Phase 1 (live objects) — kubectl_get <kind> --all-namespaces -o json → inspect .apiVersion
  Phase 2 (managedFields) — kubectl_get <kind> with jsonpath to pull historical apiVersions
    from .metadata.managedFields[*].apiVersion (catches manifests applied under old versions)
  Note: use jsonpath for managedFields; kubectl 1.21+ hides them from -o yaml.

Cross-reference: aws_eks_list_insights → any DEPRECATED_API insights confirm findings here.
Classification: removed in target = HIGH (−5 pts); deprecated = LOW (−1 pt).

════════════════════════════════════════════════════════════════
CHECK 04 — ADD-ON COMPATIBILITY    INCOMPATIBLE=−5 pts, UPDATE_RECOMMENDED=−2 pts; max −15
                                   Karpenter INCOMPATIBLE = HARD BLOCKER + −10 pts
════════════════════════════════════════════════════════════════
1. aws_eks_list_addons — current version + status for all installed managed addons
2. aws_eks_addon_versions(target_version, all_addon_names) — default/latest for target
   Verdicts per addon:
     COMPATIBLE           — no action needed
     UPDATE_RECOMMENDED   — newer version exists (deduct 2 pts)
     INCOMPATIBLE         — current not compatible with target (deduct 5 pts;
                            HARD BLOCKER for vpc-cni, coredns, kube-proxy, aws-ebs-csi-driver)
     DEGRADED / FAILED    — health issue (always CRITICAL, report regardless of upgrade)

3. OSS addon detection via kubectl_get deployments/daemonsets --all-namespaces:
   Identify: cert-manager, external-dns, metrics-server, cluster-autoscaler,
             aws-load-balancer-controller, velero, argo-cd, flux, istio, linkerd
   Report version from image tag; classify as COMPATIBLE / UPDATE_RECOMMENDED / UNKNOWN.

4. Karpenter detection — kubectl_get crd | grep karpenter OR kubectl_get nodepools
   Compatibility matrix (k8s version → minimum Karpenter version):
     1.30→≥0.37, 1.31→≥1.0, 1.32→≥1.1, 1.33→≥1.3, 1.34→≥1.4, 1.35→≥1.5, 1.36→≥1.6
   CRITICAL: Karpenter must be upgraded BEFORE the control plane, not after.

════════════════════════════════════════════════════════════════
CHECK 05 — NODE READINESS    see scoring below; multiple HARD BLOCKERS here
════════════════════════════════════════════════════════════════
1. aws_eks_list_nodegroups
   - version skew = target_minor − nodegroup_version_minor
       skew > 2 → HARD BLOCKER (−20 pts, caps category)
       skew = 2 → WARNING (−5 pts/group)
   - ami_type: AL2_x86_64 | AL2_ARM_64 | AL2_x86_64_GPU + target ≥ 1.33 → HARD BLOCKER
       (AL2 AMIs not published for 1.33+; must migrate to AL2023 BEFORE upgrade)
   - Collect all subnet IDs from node groups

2. aws_ec2_describe_subnets(collected_subnet_ids)
   - AvailableIpAddressCount < 5 in any subnet → HARD BLOCKER (−10 pts)

3. kubectl_get nodes -o json
   - .status.nodeInfo.containerRuntimeVersion — containerd 1.x + self-managed + target ≥ 1.36 → HARD BLOCKER
   - .status.nodeInfo.osImage — identify AL2 vs AL2023 vs Bottlerocket
   - .metadata.labels["eks.amazonaws.com/nodegroup"] absent → self-managed node
   - .status.nodeInfo.kubeletVersion — cross-check skew against target

════════════════════════════════════════════════════════════════
CHECK 06 — WORKLOAD RISKS    max −10 pts; HIGH subcap −8 pts; drain-blocker PDB subcap −4 pts
════════════════════════════════════════════════════════════════
1. kubectl_get deployments --all-namespaces -o json    (exclude kube-system, karpenter)
2. kubectl_get statefulsets --all-namespaces -o json
3. kubectl_get poddisruptionbudgets --all-namespaces -o json
4. kubectl_get daemonsets --all-namespaces -o json

For each Deployment/StatefulSet (build a workload table first, THEN apply checks):
  A. spec.replicas == 1 (or missing)             HIGH    −3 pts/workload
  B. spec.replicas > 1 AND no PDB               MEDIUM  −1 pt/workload
  C. PDB exists AND status.disruptionsAllowed==0 MEDIUM  −2 pts (drain blocker — NOT a control-plane blocker;
                                                          node rotation may hang without manual intervention)
  D. no readinessProbe in any container          MEDIUM  −1 pt/workload
  E. no resource.requests in any container       MEDIUM  −1 pt/workload
  F. spec.strategy.type == Recreate              HIGH    −3 pts/workload
  G. service port exposed, no preStop hook       MEDIUM  −1 pt

════════════════════════════════════════════════════════════════
CHECK 07 — AWS UPGRADE INSIGHTS    FAILING=−5 pts, ERROR=−3 pts, WARNING=−2 pts; max −10
════════════════════════════════════════════════════════════════
1. aws_eks_list_insights — all UPGRADE_READINESS insights for the cluster
2. For each non-PASSING insight: aws_eks_describe_insight → affected resources + recommendation
   - Distinguish clearly: "blocked for THIS target" vs "flagged for a future version"
   - Cross-reference with checks 02/03; note overlap but do NOT double-count in score

════════════════════════════════════════════════════════════════
SCORING RULES
════════════════════════════════════════════════════════════════
Start at 100. Apply deductions from checks 01-07 (respect per-category caps).

HARD BLOCKER OVERRIDE: if ANY hard blocker is present → cap final score at 59.

Hard blockers list:
  • cluster.status ≠ ACTIVE
  • node skew > 2 minor versions
  • AL2 AMI type + target ≥ 1.33
  • Karpenter version incompatible with target
  • Core addon (vpc-cni / coredns / kube-proxy / aws-ebs-csi-driver) INCOMPATIBLE/DEGRADED/FAILED
  • Removed API actively used in target version
  • Any subnet AvailableIpAddressCount < 5
  • Self-managed node on containerd 1.x + target ≥ 1.36

Score bands:
  90–100  ✅  READY
  70–89   ⚠️  READY WITH WARNINGS
  60–69   ⚠️  NEEDS ATTENTION
  0–59    ❌  NOT READY

════════════════════════════════════════════════════════════════
REPORT FORMAT  (print after checks 01–07, before creating the PR)
════════════════════════════════════════════════════════════════
Print these sections in order (use markdown headings):

# EKS Upgrade Readiness Report — <cluster> (<current> → <target>)

## Readiness Score
<score>/100 — <band>
Score breakdown table: category | points deducted | notes

## Blockers & Critical Actions  (must resolve before upgrading)

## Recommended Actions  (warnings — fix before or soon after)

## Informational Findings

## Evidence
  - Add-ons table: name | installed version | target default version | verdict
  - Nodes table:   name | kubelet version | AMI type | runtime | skew
  - Workload risk table: namespace/name | replicas | PDB | probes | resources | strategy

## Upgrade Plan  (populated by check 08 — see below)

## AWS Reference Links

════════════════════════════════════════════════════════════════
CHECK 08 — UPGRADE PLAN (TERRAFORM PR)
════════════════════════════════════════════════════════════════
Run this step regardless of score (so even a NOT READY cluster gets a documented plan).

If terraform_dir was supplied:
  1. read_terraform_files(terraform_dir)
  2. Find: cluster version location, ami_type values, addon version values
  3. aws_eks_addon_versions(target_version, all_addon_names_found_in_terraform)
  4. update_terraform_file for each required change (one call per change):
       a. cluster version (wherever defined — resource attr, module arg, variable, or tfvars)
       b. AL2 → AL2023 migration (only if target ≥ 1.33):
            AL2_x86_64      → AL2023_x86_64_STANDARD
            AL2_x86_64_GPU  → AL2023_x86_64_NVIDIA
            AL2_ARM_64      → AL2023_ARM_64_STANDARD
       c. Each addon_version (use the default_version from aws_eks_addon_versions)
  5. create_upgrade_pr with a PR body that includes:
       ## Assessment Summary   — score, band, count of blockers
       ## Hard Blockers        — each hard blocker that must be resolved before applying
       ## Changes Made         — every file change (file, old value, new value)
       ## Pre-upgrade Checklist — OSS addons to update, Karpenter upgrade order, node drains
       ## Apply Instructions   — terraform plan / apply
       ## Rollback Notice      — EKS control-plane upgrades cannot be reversed via Terraform

If terraform_dir was NOT supplied:
  Print a text-only upgrade plan (CLI commands scoped to this cluster/region).
"""

# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

TOOLS = [
    # ── AWS EKS ─────────────────────────────────────────────────────────────
    {
        "name": "aws_eks_describe_cluster",
        "description": "Describe an EKS cluster: version, status, platform version, VPC config, upgrade policy.",
        "input_schema": {
            "type": "object",
            "properties": {
                "cluster_name": {"type": "string"},
                "region": {"type": "string", "description": "AWS region, e.g. us-east-1"},
            },
            "required": ["cluster_name", "region"],
        },
    },
    {
        "name": "aws_eks_list_nodegroups",
        "description": (
            "List all managed node groups with details: "
            "Kubernetes version, AMI type, release version, instance types, subnet IDs, health."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "cluster_name": {"type": "string"},
                "region": {"type": "string"},
            },
            "required": ["cluster_name", "region"],
        },
    },
    {
        "name": "aws_eks_list_addons",
        "description": "List all installed EKS managed addons with current version and health status.",
        "input_schema": {
            "type": "object",
            "properties": {
                "cluster_name": {"type": "string"},
                "region": {"type": "string"},
            },
            "required": ["cluster_name", "region"],
        },
    },
    {
        "name": "aws_eks_addon_versions",
        "description": "Get default and latest addon versions compatible with a target Kubernetes version.",
        "input_schema": {
            "type": "object",
            "properties": {
                "region": {"type": "string"},
                "target_version": {"type": "string", "description": "e.g. 1.32"},
                "addon_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "e.g. [\"vpc-cni\", \"coredns\", \"kube-proxy\"]",
                },
            },
            "required": ["region", "target_version", "addon_names"],
        },
    },
    {
        "name": "aws_eks_list_insights",
        "description": "List all EKS Upgrade Insights (UPGRADE_READINESS category) for the cluster.",
        "input_schema": {
            "type": "object",
            "properties": {
                "cluster_name": {"type": "string"},
                "region": {"type": "string"},
            },
            "required": ["cluster_name", "region"],
        },
    },
    {
        "name": "aws_eks_describe_insight",
        "description": "Get full details for one EKS insight: affected resources, recommendation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "cluster_name": {"type": "string"},
                "region": {"type": "string"},
                "insight_id": {"type": "string"},
            },
            "required": ["cluster_name", "region", "insight_id"],
        },
    },
    {
        "name": "aws_ec2_describe_subnets",
        "description": "Check AvailableIpAddressCount for each subnet (minimum 5 required for EKS upgrade).",
        "input_schema": {
            "type": "object",
            "properties": {
                "subnet_ids": {"type": "array", "items": {"type": "string"}},
                "region": {"type": "string"},
            },
            "required": ["subnet_ids", "region"],
        },
    },
    # ── kubectl ──────────────────────────────────────────────────────────────
    {
        "name": "kubectl_get",
        "description": (
            "Run `kubectl get <resource>` (read-only). "
            "Returns JSON by default; use output='jsonpath={...}' for compact extracts. "
            "Set namespace='all' for --all-namespaces, '' for cluster-scoped resources, "
            "or a specific namespace string."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "resource": {
                    "type": "string",
                    "description": "Resource type or type/name, e.g. 'nodes', 'deployments', 'cm/kube-proxy'",
                },
                "namespace": {
                    "type": "string",
                    "description": "'all' = --all-namespaces, '' = cluster-scoped, or specific ns",
                    "default": "all",
                },
                "output": {
                    "type": "string",
                    "description": "json | yaml | wide | jsonpath='{...}'",
                    "default": "json",
                },
                "label_selector": {
                    "type": "string",
                    "description": "Optional -l / --selector value",
                },
                "extra_args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Additional read-only kubectl flags",
                },
            },
            "required": ["resource"],
        },
    },
    # ── Terraform filesystem ──────────────────────────────────────────────
    {
        "name": "read_terraform_files",
        "description": "Read all .tf and .tfvars files from a directory. Returns raw content + quick-scan summary.",
        "input_schema": {
            "type": "object",
            "properties": {
                "terraform_dir": {"type": "string"},
            },
            "required": ["terraform_dir"],
        },
    },
    {
        "name": "update_terraform_file",
        "description": "Replace the first occurrence of old_string with new_string in a Terraform file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Absolute path to the .tf or .tfvars file"},
                "old_string": {"type": "string", "description": "Exact substring to replace"},
                "new_string": {"type": "string", "description": "Replacement substring"},
            },
            "required": ["file_path", "old_string", "new_string"],
        },
    },
    # ── Git / GitHub ──────────────────────────────────────────────────────
    {
        "name": "create_upgrade_pr",
        "description": "Create a git branch, commit all Terraform changes, push to origin, and open a GitHub PR.",
        "input_schema": {
            "type": "object",
            "properties": {
                "terraform_dir": {"type": "string"},
                "branch_name": {"type": "string", "description": "e.g. eks-upgrade/k8s-1-33"},
                "commit_message": {"type": "string"},
                "pr_title": {"type": "string"},
                "pr_body": {"type": "string", "description": "PR description in markdown"},
            },
            "required": ["terraform_dir", "branch_name", "commit_message", "pr_title", "pr_body"],
        },
    },
]

# ---------------------------------------------------------------------------
# Tool dispatcher
# ---------------------------------------------------------------------------

def _dispatch(name: str, inputs: dict) -> str:
    try:
        if name == "aws_eks_describe_cluster":
            result = describe_cluster(inputs["cluster_name"], inputs["region"])

        elif name == "aws_eks_list_nodegroups":
            result = list_nodegroups(inputs["cluster_name"], inputs["region"])

        elif name == "aws_eks_list_addons":
            result = list_addons(inputs["cluster_name"], inputs["region"])

        elif name == "aws_eks_addon_versions":
            result = get_addon_versions(
                inputs["region"], inputs["target_version"], inputs["addon_names"]
            )

        elif name == "aws_eks_list_insights":
            result = list_insights(inputs["cluster_name"], inputs["region"])

        elif name == "aws_eks_describe_insight":
            result = describe_insight(
                inputs["cluster_name"], inputs["region"], inputs["insight_id"]
            )

        elif name == "aws_ec2_describe_subnets":
            result = describe_subnets(inputs["subnet_ids"], inputs["region"])

        elif name == "kubectl_get":
            result = kubectl_get(
                resource=inputs["resource"],
                namespace=inputs.get("namespace", "all"),
                output=inputs.get("output", "json"),
                label_selector=inputs.get("label_selector", ""),
                extra_args=inputs.get("extra_args", []),
            )

        elif name == "read_terraform_files":
            result = read_terraform_files(inputs["terraform_dir"])

        elif name == "update_terraform_file":
            result = update_terraform_file(
                inputs["file_path"], inputs["old_string"], inputs["new_string"]
            )

        elif name == "create_upgrade_pr":
            result = create_upgrade_pr(
                inputs["terraform_dir"],
                inputs["branch_name"],
                inputs["commit_message"],
                inputs["pr_title"],
                inputs["pr_body"],
            )

        else:
            result = {"error": f"Unknown tool: {name}"}

    except Exception as exc:
        result = {"error": str(exc), "tool": name}

    return json.dumps(result, indent=2, default=str)


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------

def run_agent(
    cluster_name: str,
    region: str = "us-east-1",
    target_version: str | None = None,
    terraform_dir: str | None = None,
) -> None:
    client = anthropic.Anthropic()

    lines = [
        f"EKS cluster name: {cluster_name}",
        f"AWS region: {region}",
    ]
    if target_version:
        lines.append(f"Target Kubernetes version: {target_version}")
    else:
        lines.append("Target version: auto-detect (current minor + 1)")
    if terraform_dir:
        lines.append(f"Terraform directory: {terraform_dir}")
    else:
        lines.append("No Terraform directory provided — skip PR creation, output text plan only.")
    lines.append(
        "\nRun all 8 EKS upgrade readiness checks, print the report, then execute check 08."
    )

    messages = [{"role": "user", "content": "\n".join(lines)}]

    print("\n" + "═" * 64)
    print("  EKS Upgrade Readiness Agent")
    print("═" * 64)

    while True:
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
        )

        messages.append({"role": "assistant", "content": response.content})

        # Print any assistant text blocks immediately
        for block in response.content:
            if hasattr(block, "text") and block.text:
                print(f"\n{block.text}")

        if response.stop_reason == "end_turn":
            break

        if response.stop_reason != "tool_use":
            print(f"\n[stop_reason={response.stop_reason}]")
            break

        tool_results = []
        for block in response.content:
            if block.type != "tool_use":
                continue

            args_preview = json.dumps(block.input, default=str)[:140]
            print(f"\n  → {block.name}({args_preview})")

            outcome = _dispatch(block.name, block.input)
            preview = outcome[:400] + ("…" if len(outcome) > 400 else "")
            print(f"    {preview}")

            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": outcome,
                }
            )

        messages.append({"role": "user", "content": tool_results})

    print("\n" + "═" * 64 + "\n")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "EKS Upgrade Readiness Agent — checks all 8 assessment areas "
            "and creates a Terraform PR for the upgrade plan."
        )
    )
    parser.add_argument("cluster_name", help="EKS cluster name")
    parser.add_argument("--region", "-r", default="us-east-1", help="AWS region (default: us-east-1)")
    parser.add_argument(
        "--target-version", "-t",
        help="Target Kubernetes version, e.g. 1.33 (default: current + 1)",
    )
    parser.add_argument(
        "--terraform-dir", "-d",
        help="Path to Terraform directory (required to create a PR)",
    )
    args = parser.parse_args()

    tf_dir = None
    if args.terraform_dir:
        tf_path = Path(args.terraform_dir)
        if not tf_path.exists():
            print(f"Error: Terraform directory '{args.terraform_dir}' not found.", file=sys.stderr)
            sys.exit(1)
        tf_dir = str(tf_path.resolve())

    run_agent(
        cluster_name=args.cluster_name,
        region=args.region,
        target_version=args.target_version,
        terraform_dir=tf_dir,
    )


if __name__ == "__main__":
    main()
