import os
from nightwatch.providers.base import ProviderRegistry
from .prometheus import PrometheusProvider
from .loki import LokiProvider
from .kubernetes import KubernetesProvider
from .github import GitHubProvider
from .github_issues import GitHubIssuesProvider
from .datadog import DatadogProvider
from .pagerduty import PagerDutyProvider
from .aws import AwsProvider
from .composite import CompositeProvider


def build_registry_from_env(settings, scenario_provider=None, extra_providers=()):
    live = []
    if os.getenv('PROMETHEUS_URL'):
        live.append(PrometheusProvider(os.environ['PROMETHEUS_URL'], token=os.getenv('PROMETHEUS_TOKEN')))
    if os.getenv('LOKI_URL'):
        live.append(LokiProvider(os.environ['LOKI_URL'], token=os.getenv('LOKI_TOKEN')))
    if os.getenv('KUBE_API_URL') and os.getenv('KUBE_TOKEN'):
        live.append(KubernetesProvider(os.environ['KUBE_API_URL'], os.environ['KUBE_TOKEN'], ca=os.getenv('KUBE_CA') or None))
    if os.getenv('GITHUB_TOKEN') and os.getenv('GITHUB_REPOS'):
        repos = {}
        for entry in os.environ['GITHUB_REPOS'].split(','):
            service, sep, repo = entry.partition('=')
            if sep and service.strip() and repo.strip():
                repos[service.strip()] = repo.strip()
        if repos:
            live.extend([GitHubProvider(os.environ['GITHUB_TOKEN'], repos), GitHubIssuesProvider(os.environ['GITHUB_TOKEN'], repos)])
    if os.getenv('AWS_REGION'):
        aws = AwsProvider(os.environ['AWS_REGION'])
        # Only expose mapped capabilities when their mapping is configured.
        aws.tools = [s for s in aws.tools if s.name == 'deploy_history' or (s.name == 'logs_query' and os.getenv('AWS_LOG_GROUPS')) or (s.name == 'metrics_query' and os.getenv('AWS_METRIC_DIMENSIONS'))]
        live.append(aws)
    if os.getenv('DATADOG_API_KEY') and os.getenv('DATADOG_APP_KEY'):
        live.append(DatadogProvider(os.environ['DATADOG_API_KEY'], os.environ['DATADOG_APP_KEY'], os.getenv('DATADOG_SITE', 'datadoghq.com')))
    if os.getenv('PAGERDUTY_TOKEN'):
        live.append(PagerDutyProvider(os.environ['PAGERDUTY_TOKEN']))
    if os.getenv('RUNBOOKS_DIR'):
        from nightwatch.runbooks import RunbookProvider, RunbookStore
        live.append(RunbookProvider(RunbookStore(os.environ['RUNBOOKS_DIR'])))
    registry = ProviderRegistry([scenario_provider] if scenario_provider is not None else [])
    names = {s.name for p in live for s in p.tools}
    for name in sorted(names):
        members = [p for p in live if any(s.name == name for s in p.tools)]
        # A per-tool wrapper prevents registering unrelated member tools twice.
        composite = CompositeProvider('composite', members) if len(members) > 1 else members[0]
        composite_specs = [s for s in composite.tools if s.name == name]
        if len(members) == 1 and len(members[0].tools) > 1:
            composite = CompositeProvider(members[0].name, members)
        composite.tools = composite_specs
        registry.register(composite)
    # Providers built by the caller (for example the DB-backed incident memory) join as they are: this package
    # stays free of safety/effects imports, so the caller owns their construction.
    for provider in extra_providers:
        registry.register(provider)
    return registry


def tool_health(registry):
    result = {}
    for spec in registry.all_specs():
        if spec.mutates:
            continue
        provider = registry.provider_for(spec.name)
        sources = [p.name for p in provider.providers if any(s.name == spec.name for s in p.tools)] if isinstance(provider, CompositeProvider) else [provider.name]
        current = result.get(spec.capability, [])
        if isinstance(current, str):
            current = [current]
        result[spec.capability] = list(dict.fromkeys(current + sources))
    return {cap: ('fixture' if names == ['fixtures'] else 'live' if len(names) == 1 else names) for cap, names in result.items()}
