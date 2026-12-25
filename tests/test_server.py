import asyncio
import json

from mcp import Client

from njtransit_mcp import server
from mcp.server.mcpserver import MCPServer


def call(tool, args, srv=server.mcp):
    async def go():
        async with Client(srv) as c:
            r = await c.call_tool(tool, args)
            return json.loads(r.content[0].text)

    return asyncio.run(go())


def test_every_tool_is_listed_and_described():
    async def go():
        async with Client(server.mcp) as c:
            return (await c.list_tools()).tools

    tools = asyncio.run(go())
    assert len(tools) == len(server.TOOLS) == 14
    assert all(t.description and t.annotations.read_only_hint for t in tools)


def test_calls():
    assert call("next_trains", {"from_station": "NYP", "to_station": "Princeton"})["trips"]
    assert call("find_bus_stop", {"query": "Main St at Broadway, Paterson"})["stops"][0]["stop_id"] == "27328"
    assert call("stops_near", {"lat": 40.918, "lon": -74.17})["bus_routes"][0]["route"] == "161"
    s = call("stops_on_street", {"street": "Main Street", "town": "Paterson"})
    assert s["stretches"][0]["towns"] == ["Paterson"]


def test_tools_can_share_a_server_with_another_agency():
    both = MCPServer(name="both")
    server.register(both, "njt_")
    assert call("njt_find_station", {"query": "Rahway"}, both)["stations"][0]["name"] == "Rahway"
