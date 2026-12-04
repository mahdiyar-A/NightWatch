import json
import pytest
from nightwatch.config import Settings
from nightwatch.orchestrator import NightWatch
from nightwatch.mcp_server import MCPTools


@pytest.mark.asyncio
async def test_investigation_and_read_only(db, fixtures_dir):
    nw = NightWatch(db, Settings(fixtures_dir=str(fixtures_dir), recurrence_mode='off'))
    tools = MCPTools(nw)
    result = await tools.investigate('checkout outage', 'checkout', scenario='oom_killed')
    await nw.wait_for_idle()
    detail = await tools.get_incident(result['incident_id'])
    assert detail['status'] == 'investigated'
    assert detail['report_markdown']
    assert isinstance(detail['not_checked'], list)
    assert (await tools.list_incidents())[0]['id'] == result['incident_id']
    assert await db.fetchval('SELECT count(*) FROM effects WHERE incident_id=$1', result['incident_id']) == 0
    assert not await db.fetchval('SELECT count(*) FROM tool_calls WHERE incident_id=$1 AND mutates', result['incident_id'])


@pytest.mark.asyncio
async def test_validation_and_runbooks(db, fixtures_dir):
    tools = MCPTools(NightWatch(db, Settings(fixtures_dir=str(fixtures_dir))))
    for args in [('', 'checkout'), ('outage', ''), ('outage', 'checkout', 'bogus'), ('outage', 'checkout', 'high', '../bad')]:
        with pytest.raises(ValueError):
            await tools.investigate(*args)
    with pytest.raises(ValueError):
        await tools.get_incident(0)
    with pytest.raises(ValueError):
        await tools.list_incidents(0)
    with pytest.raises(ValueError):
        await tools.search_runbooks(' ')
    results = await tools.search_runbooks('memory')
    assert all('id' in r and 'snippet' in r for r in results)
    assert len(json.dumps(results)) <= 20000
