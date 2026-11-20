"""Compile a saved drawing to the existing dependency runner, without changing it.

Bindings refer to owner-configured gateway agents. Drawing metadata never grants
tools or permissions. Unsupported canvas behavior is rejected before submission.
"""
import math
import re

from .boards import BoardError, validate_board
from .placement import binding, is_local
from .. import license as L


def compile_canvas(drawing, agents, endpoints, mission, mode="hybrid", budget_usd=1, resource_map=None, prices=None):
    if mode not in ("cloud", "hybrid", "local"):
        raise BoardError("Choose cloud, hybrid or local mode")
    if not isinstance(mission, str) or not mission.strip():
        raise BoardError("Enter a mission")
    try: budget = float(budget_usd)
    except (ValueError, TypeError): raise BoardError('Set a positive finite spend cap') from None
    if not math.isfinite(budget) or budget <= 0:
        raise BoardError("Set a positive finite spend cap")
    available = {a["id"]: a for a in agents}
    eps = {e["id"]: e for e in endpoints}
    nodes = drawing.get("agents") or []
    ids = [a["id"] for a in nodes]
    if not ids or len(ids) != len(set(ids)):
        raise BoardError("Drawing needs agents with unique IDs")
    if len(ids) > 64 or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(i)) for i in ids):
        raise BoardError("Use at most 64 agents with simple letter, number, underscore or hyphen IDs")
    steps, placement = [], []
    for a in nodes:
        name = a.get("name", a["id"])
        if a.get("paused") or (a.get("look") or {}).get("shape") == "terminal":
            raise BoardError(f"{name}: paused and terminal nodes cannot run as dependency steps")
        if a.get("gambits") or (a.get("subagents") or {}).get("enabled") or a.get("mcp"):
            raise BoardError(f"{name}: gambits, subagents and canvas MCP need the Floor runtime")
        if a.get("verification"):
            raise BoardError(f"{name}: Floor verification is not a gateway validator; remove it or use Floor")
        aid = a.get("gateway_agent")
        if aid not in available:
            raise BoardError(f"{name}: choose a configured agent in Identity → Execution agent")
        bound = available[aid]
        effective = L.effective(drawing, a)
        department = L.dept_of(drawing, a) or {}
        policy = department.get('policy') or {}
        ep = eps.get(bound["endpoint"])
        if not ep:
            raise BoardError(f"{name}: reconnect endpoint {bound['endpoint']} in Model & Agent Hub")
        local = is_local(ep)
        if mode == "local" and not local:
            raise BoardError(f"{name}: local mode requires a loopback model")
        if mode == "cloud" and local:
            raise BoardError(f"{name}: cloud mode needs a cloud endpoint")
        if ep.get("paid") and not ep.get("authorized"):
            raise BoardError(f"{name}: authorize endpoint spending in Model & Agent Hub first")
        if ep.get('paid') and not effective['license'].get('paid_allowed'):
            reason = 'department policy forbids paid execution' if policy.get('paid_allowed') is False else 'enable paid execution for this node in Execution or License'
            raise BoardError(f'{name}: {reason}')
        if any(float(v or 0) > 0 for v in (department.get('limits') or {}).values()):
            raise BoardError(f'{name}: collective department caps require the Floor runtime')
        if ep.get('protocol') == 'cli':
            raise BoardError(f"{name}: use a metered API endpoint for a drawing budget; CLI billing cannot be reserved accurately")
        price = (prices or {}).get(bound['model'])
        if ep.get('paid') and prices is not None and price is None:
            raise BoardError(f"{name}: configure model rates in Model & Agent Hub before running paid requests")
        resource = (resource_map or {}).get(bound['endpoint'])
        if resource and resource.get('unavailable'):
            raise BoardError(f"{name}: {resource['unavailable']}")
        if resource and resource.get('kind') == 'gpu' and not effective['license'].get('gpu'):
            raise BoardError(f'{name}: enable managed GPU use for this node in Execution or License')
        supported = {'list_files', 'read_file', 'grep', 'find_files', 'write_file', 'edit_file', 'fetch_url'}
        offered = set(bound.get('tools') if bound.get('tools') is not None else
                      ['list_files', 'read_file', 'grep', 'find_files', 'write_file', 'edit_file', 'fetch_url'])
        if 'write_file' in offered: offered.add('edit_file')
        if 'read_file' in offered: offered.update(('grep', 'find_files'))
        if not (bound.get('permissions') or {}).get('write'): offered.difference_update(('write_file', 'edit_file'))
        if not (bound.get('permissions') or {}).get('web'): offered.discard('fetch_url')
        requested = set(a.get('tools') or [])
        if requested - supported: raise BoardError(f'{name}: choose file/web tools in Execution; terminal and MCP tools require Floor')
        if requested - offered: raise BoardError(f'{name}: configured profile does not grant the requested node tools; update it in Execution')
        permissions = {'write': a.get('permissions') in ('workspace-write', 'network') and bool((bound.get('permissions') or {}).get('write')),
                       'web': a.get('permissions') == 'network' and bool((bound.get('permissions') or {}).get('web')), 'terminal': 'none'}
        if mode == 'local' and permissions['web']:
            raise BoardError(f'{name}: local mode requires web access off on this node')
        if requested.intersection(('write_file', 'edit_file')) and not permissions['write']:
            raise BoardError(f'{name}: node permissions prohibit file writes; update tools or permissions in Execution')
        if 'fetch_url' in requested and not permissions['web']:
            raise BoardError(f'{name}: node permissions prohibit web access; update tools or permissions in Execution')
        denied = requested.intersection(policy.get('tools_deny') or [])
        if denied: raise BoardError(f'{name}: department policy denies configured tools: {", ".join(sorted(denied))}')
        if (a.get('memory') or {}).get('shared') or (a.get('memory') or {}).get('mode') == 'readwrite' or (a.get('license') or {}).get('fallbacks'):
            raise BoardError(f'{name}: shared memory and configured fallbacks require the Floor runtime')
        limits = {}
        for key in ('token_budget', 'spend_cap_usd', 'max_seconds'):
            try: value = float((effective.get('limits') or {}).get(key) or 0)
            except (ValueError, TypeError): raise BoardError(f'{name}: {key} must be finite and nonnegative') from None
            if not math.isfinite(value) or value < 0 or (key == 'token_budget' and value != int(value)):
                raise BoardError(f'{name}: {key} must be finite and nonnegative; token budgets use whole tokens')
            if value > 0: limits[key] = value
        prompt = "\n\n".join(x for x in (mission.strip(), a.get("soul", ""), a.get("instructions", "")) if x)
        step = {"id": a["id"], "agent": aid, "prompt": prompt, "needs": [], "max_attempts": 1,
                'endpoint_binding': binding(ep, price), 'limits': limits,
                'agent_overrides': {'tools': sorted(requested), 'permissions': permissions, 'strict_tools': True}}
        if resource: step['resource'] = resource
        steps.append(step)
        placement.append({"id": a["id"], "name": name, "agent": aid, "endpoint": bound["endpoint"],
                          "model": bound["model"], "placement": "local" if local else "cloud",
                          "tools": bound.get("tools"), "permissions": bound.get("permissions"),
                          "estimated_usd": None, 'resource': resource,
                          'model_rates_per_million': list(price) if price is not None else None})
    by_id = {s["id"]: s for s in steps}
    for e in drawing.get("edges") or []:
        if e.get("from") not in by_id or e.get("to") not in by_id:
            raise BoardError("A connector points to a missing agent")
        if e.get("approval"):
            raise BoardError("Approval connectors require the Floor runtime")
        if e.get("kind", "delegate") not in ("delegate", "both"):
            raise BoardError("Report-only connectors require the Floor runtime")
        source = next(a for a in nodes if a['id'] == e['from'])
        target_node = next(a for a in nodes if a['id'] == e['to'])
        if (source.get('license') or {}).get('comms', {}).get('delegate') is False or (target_node.get('license') or {}).get('comms', {}).get('receive') is False:
            raise BoardError('A connector is disabled by its source or receiver communication license')
        target = by_id[e["to"]]
        if e["from"] not in target["needs"]:
            target["needs"].append(e["from"])
            target["prompt"] += "\n\nUpstream result:\n{{" + e["from"] + ".text}}"
    board = {"id": drawing["board_id"], "steps": steps, "budget_usd": budget, "hold_uncertain": True,
             'scoped_budget': True, 'agent_bindings': {s['agent']: available[s['agent']] for s in steps}}
    validate_board(board, available)
    return {"board": board, "mode": mode, "placement": placement,
            "estimated_usd": None, "budget_usd": budget,
            "notice": "Node and department permissions apply. Model requests share the run budget and provider limits. Reservations use your configured rates; actual provider billing may differ."}
