"""Generate least-privilege Kubernetes read permissions from the adapter allowlist."""
from collections import defaultdict
import re

import yaml

from .kubernetes import KINDS


def generate_rbac(namespace: str | None = None) -> str:
    """Return a ServiceAccount, read-only role and binding as YAML documents."""
    if namespace is not None and (len(namespace) > 63 or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", namespace)):
        raise ValueError("invalid namespace")
    grouped = defaultdict(set)
    for prefix, resource, namespaced in KINDS.values():
        if namespace and not namespaced:
            continue
        if resource == "secrets" or "*" in resource:
            raise ValueError("unsafe Kubernetes resource in KINDS")
        parts = prefix.split("/")
        group = "" if parts[0] == "api" else parts[1]
        grouped[group].add(resource)
    rules = [{"apiGroups": [group], "resources": sorted(resources), "verbs": ["get", "list"]}
             for group, resources in sorted(grouped.items())]
    name = "nightwatch-readonly"
    account_namespace = namespace or "default"
    role_kind = "Role" if namespace else "ClusterRole"
    metadata = {"name": name}
    if namespace:
        metadata["namespace"] = namespace
    documents = [
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": name, "namespace": account_namespace}},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": role_kind, "metadata": metadata, "rules": rules},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": role_kind + "Binding", "metadata": metadata.copy(),
         "subjects": [{"kind": "ServiceAccount", "name": name, "namespace": account_namespace}],
         "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": role_kind, "name": name}},
    ]
    return yaml.safe_dump_all(documents, sort_keys=False)
