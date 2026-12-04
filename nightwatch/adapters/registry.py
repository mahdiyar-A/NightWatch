import os
from nightwatch.providers.base import ProviderRegistry
from .prometheus import PrometheusProvider
from .loki import LokiProvider
from .kubernetes import KubernetesProvider
from .github import GitHubProvider


def build_registry_from_env(settings, scenario_provider=None):
    registry = ProviderRegistry([scenario_provider] if scenario_provider is not None else [])
    if os.getenv('PROMETHEUS_URL'):
        registry.register(PrometheusProvider(os.environ['PROMETHEUS_URL'], token=os.getenv('PROMETHEUS_TOKEN')))
    if os.getenv('LOKI_URL'):
        registry.register(LokiProvider(os.environ['LOKI_URL'], token=os.getenv('LOKI_TOKEN')))
    if os.getenv('KUBE_API_URL') and os.getenv('KUBE_TOKEN'):
        registry.register(KubernetesProvider(os.environ['KUBE_API_URL'], os.environ['KUBE_TOKEN'], ca=os.getenv('KUBE_CA') or None))
    if os.getenv('GITHUB_TOKEN') and os.getenv('GITHUB_REPOS'):
        repos = {}
        for entry in os.environ['GITHUB_REPOS'].split(','):
            service, sep, repo = entry.partition('=')
            if sep and service.strip() and repo.strip():
                repos[service.strip()] = repo.strip()
        if repos:
            registry.register(GitHubProvider(os.environ['GITHUB_TOKEN'], repos))
    if os.getenv('RUNBOOKS_DIR'):
        from nightwatch.runbooks import RunbookProvider, RunbookStore
        registry.register(RunbookProvider(RunbookStore(os.environ['RUNBOOKS_DIR'])))
    return registry


def tool_health(registry):
    return {spec.capability: ('fixture' if registry.provider_for(spec.name).name == 'fixtures' else 'live') for spec in registry.all_specs() if not spec.mutates}
