import yaml
import pytest

from nightwatch.adapters.kubernetes import KINDS
from nightwatch.adapters.rbac import generate_rbac


@pytest.mark.parametrize("namespace", [None, "production"])
def test_rbac_is_derived_and_read_only(namespace):
    account, role, binding = list(yaml.safe_load_all(generate_rbac(namespace)))
    assert role["kind"] == ("Role" if namespace else "ClusterRole")
    assert binding["roleRef"]["kind"] == role["kind"]
    assert binding["subjects"][0]["namespace"] == account["metadata"]["namespace"]
    actual = {(group, resource) for rule in role["rules"] for group in rule["apiGroups"] for resource in rule["resources"]}
    expected = {("" if prefix.startswith("api/") else prefix.split("/")[1], resource)
                for prefix, resource, namespaced in KINDS.values() if not namespace or namespaced}
    assert actual == expected
    assert all(rule["verbs"] == ["get", "list"] for rule in role["rules"])
    assert all(resource != "secrets" and "*" not in resource for _, resource in actual)
    assert generate_rbac(namespace) == generate_rbac(namespace)


@pytest.mark.parametrize("namespace", ["", "../prod", "Prod", "a" * 64])
def test_invalid_namespace_rejected(namespace):
    with pytest.raises(ValueError):
        generate_rbac(namespace)
