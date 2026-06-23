"""Safe, read-only kubectl wrapper."""

import json
import subprocess
from typing import Any

# Hard limit to avoid flooding Claude's context with huge JSON payloads
MAX_OUTPUT_CHARS = 80_000


def kubectl_get(
    resource: str,
    namespace: str = "all",
    output: str = "json",
    label_selector: str = "",
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """
    Run `kubectl get <resource>` with read-only flags.
    Returns the raw output (JSON string or text) inside a dict.
    Output is truncated at MAX_OUTPUT_CHARS to protect context window.
    """
    cmd = ["kubectl", "get", resource]

    # Namespace flag
    if namespace == "all":
        cmd.append("--all-namespaces")
    elif namespace:
        cmd.extend(["-n", namespace])
    # empty string → cluster-scoped (no -n flag)

    # Output format
    if output:
        cmd.extend(["-o", output])

    # Optional label selector
    if label_selector:
        cmd.extend(["-l", label_selector])

    # Extra read-only args (whitelist check)
    for arg in (extra_args or []):
        if any(arg.startswith(p) for p in ["--field-selector", "--sort-by", "--chunk-size", "-A"]):
            cmd.append(arg)
        # silently drop anything that looks mutating

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
        )

        stdout = result.stdout
        stderr = result.stderr.strip()

        if result.returncode != 0:
            return {
                "error": stderr or "kubectl exited non-zero",
                "exit_code": result.returncode,
                "command": " ".join(cmd),
            }

        truncated = len(stdout) > MAX_OUTPUT_CHARS
        if truncated:
            stdout = stdout[:MAX_OUTPUT_CHARS]

        # If JSON output, parse + re-serialise so caller gets structured data
        if output == "json":
            try:
                parsed = json.loads(stdout if not truncated else stdout + '"}')
            except json.JSONDecodeError:
                parsed = None

            if parsed is not None:
                return {
                    "output": parsed,
                    "truncated": truncated,
                    "command": " ".join(cmd),
                }

        return {
            "output": stdout,
            "truncated": truncated,
            "command": " ".join(cmd),
        }

    except FileNotFoundError:
        return {
            "error": "kubectl not found. Install kubectl and configure kubeconfig.",
            "command": " ".join(cmd),
        }
    except subprocess.TimeoutExpired:
        return {
            "error": "kubectl timed out after 60 seconds",
            "command": " ".join(cmd),
        }
    except Exception as exc:
        return {"error": str(exc), "command": " ".join(cmd)}
