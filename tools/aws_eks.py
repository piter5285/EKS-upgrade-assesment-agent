"""AWS EKS and EC2 API helpers (boto3)."""

from typing import Any


def _eks(region: str):
    try:
        import boto3
        return boto3.client("eks", region_name=region)
    except ImportError:
        raise RuntimeError("boto3 not installed — run: pip install boto3")


def _ec2(region: str):
    try:
        import boto3
        return boto3.client("ec2", region_name=region)
    except ImportError:
        raise RuntimeError("boto3 not installed — run: pip install boto3")


# ─── Cluster ────────────────────────────────────────────────────────────────

def describe_cluster(cluster_name: str, region: str) -> dict[str, Any]:
    try:
        c = _eks(region).describe_cluster(name=cluster_name)["cluster"]
        return {
            "name": c["name"],
            "version": c["version"],
            "status": c["status"],
            "platform_version": c.get("platformVersion", ""),
            "upgrade_policy": c.get("upgradePolicy", {}),
            "kubernetes_network_config": c.get("kubernetesNetworkConfig", {}),
            "resources_vpc_config": c.get("resourcesVpcConfig", {}),
        }
    except Exception as exc:
        return {"error": str(exc), "cluster_name": cluster_name, "region": region}


# ─── Node groups ────────────────────────────────────────────────────────────

def list_nodegroups(cluster_name: str, region: str) -> dict[str, Any]:
    try:
        client = _eks(region)
        names = client.list_nodegroups(clusterName=cluster_name).get("nodegroups", [])
        groups = []
        for ng_name in names:
            try:
                ng = client.describe_nodegroup(
                    clusterName=cluster_name, nodegroupName=ng_name
                )["nodegroup"]
                groups.append(
                    {
                        "name": ng["nodegroupName"],
                        "status": ng["status"],
                        "kubernetes_version": ng.get("version", ""),
                        "release_version": ng.get("releaseVersion", ""),
                        "ami_type": ng.get("amiType", ""),
                        "instance_types": ng.get("instanceTypes", []),
                        "subnets": ng.get("subnets", []),
                        "capacity_type": ng.get("capacityType", ""),
                        "scaling_config": ng.get("scalingConfig", {}),
                        "health": ng.get("health", {}),
                    }
                )
            except Exception as exc:
                groups.append({"name": ng_name, "error": str(exc)})
        return {"cluster_name": cluster_name, "nodegroups": groups}
    except Exception as exc:
        return {"error": str(exc), "cluster_name": cluster_name}


# ─── Add-ons ────────────────────────────────────────────────────────────────

def list_addons(cluster_name: str, region: str) -> dict[str, Any]:
    try:
        client = _eks(region)
        names = client.list_addons(clusterName=cluster_name).get("addons", [])
        addons = []
        for addon_name in names:
            try:
                a = client.describe_addon(
                    clusterName=cluster_name, addonName=addon_name
                )["addon"]
                addons.append(
                    {
                        "name": a["addonName"],
                        "version": a["addonVersion"],
                        "status": a["status"],
                        "health": a.get("health", {}),
                        "configuration_values": a.get("configurationValues", ""),
                    }
                )
            except Exception as exc:
                addons.append({"name": addon_name, "error": str(exc)})
        return {"cluster_name": cluster_name, "addons": addons}
    except Exception as exc:
        return {"error": str(exc), "cluster_name": cluster_name}


def get_addon_versions(
    region: str, target_version: str, addon_names: list[str]
) -> dict[str, Any]:
    try:
        client = _eks(region)
        result: dict[str, Any] = {}
        for addon_name in addon_names:
            try:
                resp = client.describe_addon_versions(
                    kubernetesVersion=target_version, addonName=addon_name
                )
                addon_info = resp.get("addons", [{}])[0]
                default_ver = None
                latest_ver = None
                for ver_info in addon_info.get("addonVersions", []):
                    v = ver_info["addonVersion"]
                    if latest_ver is None:
                        latest_ver = v
                    for compat in ver_info.get("compatibilities", []):
                        if (
                            compat.get("clusterVersion") == target_version
                            and compat.get("defaultVersion")
                            and default_ver is None
                        ):
                            default_ver = v
                result[addon_name] = {
                    "default_version": default_ver,
                    "latest_version": latest_ver,
                }
            except Exception as exc:
                result[addon_name] = {"error": str(exc)}
        return {"target_version": target_version, "addon_versions": result}
    except Exception as exc:
        return {"error": str(exc)}


# ─── Upgrade Insights ────────────────────────────────────────────────────────

def list_insights(cluster_name: str, region: str) -> dict[str, Any]:
    try:
        client = _eks(region)
        resp = client.list_insights(
            clusterName=cluster_name,
            filter={"categories": ["UPGRADE_READINESS"]},
        )
        insights = []
        for item in resp.get("insights", []):
            insights.append(
                {
                    "id": item.get("id", ""),
                    "name": item.get("name", ""),
                    "status": item.get("insightStatus", {}).get("status", ""),
                    "status_reason": item.get("insightStatus", {}).get("reason", ""),
                    "category": item.get("category", ""),
                    "kubernetes_version": item.get("kubernetesVersion", ""),
                    "last_refresh": str(item.get("lastRefreshTime", "")),
                }
            )
        return {"cluster_name": cluster_name, "insights": insights}
    except Exception as exc:
        return {"error": str(exc), "cluster_name": cluster_name}


def describe_insight(
    cluster_name: str, region: str, insight_id: str
) -> dict[str, Any]:
    try:
        client = _eks(region)
        resp = client.describe_insight(clusterName=cluster_name, id=insight_id)
        insight = resp.get("insight", {})
        return {
            "id": insight.get("id", ""),
            "name": insight.get("name", ""),
            "status": insight.get("insightStatus", {}).get("status", ""),
            "description": insight.get("description", ""),
            "recommendation": insight.get("recommendation", ""),
            "additional_info": insight.get("additionalInfo", {}),
            "resources": insight.get("resources", []),
            "category_specific_summary": insight.get("categorySpecificSummary", {}),
        }
    except Exception as exc:
        return {"error": str(exc), "insight_id": insight_id}


# ─── EC2 Subnets ─────────────────────────────────────────────────────────────

def describe_subnets(subnet_ids: list[str], region: str) -> dict[str, Any]:
    if not subnet_ids:
        return {"error": "No subnet IDs provided"}
    try:
        resp = _ec2(region).describe_subnets(SubnetIds=list(set(subnet_ids)))
        subnets = [
            {
                "subnet_id": s["SubnetId"],
                "availability_zone": s["AvailabilityZone"],
                "available_ip_count": s["AvailableIpAddressCount"],
                "cidr_block": s["CidrBlock"],
                "vpc_id": s["VpcId"],
            }
            for s in resp.get("Subnets", [])
        ]
        low_ip = [s for s in subnets if s["available_ip_count"] < 5]
        return {
            "subnets": subnets,
            "low_ip_subnets": low_ip,
            "blocker": len(low_ip) > 0,
        }
    except Exception as exc:
        return {"error": str(exc), "subnet_ids": subnet_ids}
