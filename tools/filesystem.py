"""Read Terraform files and apply targeted string replacements."""

import re
from pathlib import Path
from typing import Any


def read_terraform_files(terraform_dir: str) -> dict[str, Any]:
    """
    Read all .tf and .tfvars files from a directory tree.
    Returns raw file contents plus a quick-scan summary of EKS-relevant values.
    """
    tf_dir = Path(terraform_dir)
    if not tf_dir.exists():
        return {"error": f"Directory not found: {terraform_dir}"}

    files: dict[str, str] = {}
    for pattern in ["**/*.tf", "**/*.tfvars"]:
        for f in sorted(tf_dir.glob(pattern)):
            rel = str(f.relative_to(tf_dir))
            try:
                files[rel] = f.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:
                files[rel] = f"[ERROR reading: {exc}]"

    if not files:
        return {"error": "No .tf or .tfvars files found", "dir": terraform_dir}

    combined = "\n".join(files.values())

    # Quick-scan: pull out values Claude will need to make decisions
    detected = {
        "eks_cluster_resource": bool(re.search(r'resource\s+"aws_eks_cluster"', combined)),
        "eks_node_group_resource": bool(re.search(r'resource\s+"aws_eks_node_group"', combined)),
        "eks_addon_resource": bool(re.search(r'resource\s+"aws_eks_addon"', combined)),
        "eks_module": bool(re.search(r'source\s*=\s*"[^"]*eks[^"]*"', combined, re.I)),
        # All quoted version strings next to common EKS version keys
        "version_values": re.findall(
            r'(?:cluster_version|kubernetes_version|k8s_version|eks_version|version)\s*=\s*"(1\.\d+)"',
            combined,
        ),
        "ami_types": re.findall(r'ami_type\s*=\s*"([^"]+)"', combined),
        "addon_names": re.findall(r'addon_name\s*=\s*"([^"]+)"', combined),
        "addon_versions": re.findall(r'addon_version\s*=\s*"([^"]+)"', combined),
    }

    return {
        "terraform_dir": terraform_dir,
        "files": files,          # full raw content — Claude reads and acts on this
        "detected": detected,    # quick-scan hints
    }


def update_terraform_file(file_path: str, old_string: str, new_string: str) -> dict[str, Any]:
    """
    Replace the first occurrence of `old_string` with `new_string` in a file.
    Returns success/error details.
    """
    path = Path(file_path)
    if not path.exists():
        return {"error": f"File not found: {file_path}"}

    try:
        content = path.read_text(encoding="utf-8")
    except Exception as exc:
        return {"error": f"Cannot read file: {exc}"}

    if old_string not in content:
        return {
            "error": "old_string not found in file",
            "file": file_path,
            "searched_for": old_string[:200],
        }

    count = content.count(old_string)
    new_content = content.replace(old_string, new_string, 1)

    try:
        path.write_text(new_content, encoding="utf-8")
    except Exception as exc:
        return {"error": f"Cannot write file: {exc}"}

    return {
        "success": True,
        "file": file_path,
        "occurrences_found": count,
        "replaced": 1,
        "note": "Only the first occurrence was replaced." if count > 1 else "Done.",
    }
