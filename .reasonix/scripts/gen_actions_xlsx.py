#!/usr/bin/env python3
"""Generate /tmp/dme-python-sdk-actions.xlsx surveying every registered action.

Columns: topic / action / 请求方法 / 接口路径 / loc / docstring
  - 请求方法/接口路径: every distinct REST API call extracted via ast from the
    function source (incl. intra-module delegation and DMEAPIClient helper
    methods); one xlsx row per API when an action calls several APIs
  - loc: source line count of the action function
  - docstring: line count of the zh_CN i18n docstring (funcs_zh_CN.yaml)
"""
import ast
import inspect
import os
import sys
import warnings
from pathlib import Path

warnings.filterwarnings('ignore')
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from openpyxl import Workbook

from pydme import i18n

# bash /tmp -> Windows user Temp directory
OUT = Path(os.environ.get('TEMP') or '/tmp') / 'dme-python-sdk-actions.xlsx'

VERBS = ('get', 'post', 'put', 'delete')


def dedent_like(src):
    """Strip leading indentation so nested defs parse standalone."""
    lines = src.split('\n')
    if not lines:
        return src
    strip = len(lines[0]) - len(lines[0].lstrip())
    return '\n'.join(ln[strip:] if ln[:strip].isspace() else ln for ln in lines)


def _is_url(v):
    return isinstance(v, str) and (v.startswith('/') or v.startswith('http'))


def _arg_urls(arg, consts, live):
    """All candidate URLs an argument may hold.

    A Name may be assigned different URL constants in different if/elif
    branches before the single call site (e.g. health_query_data,
    failover_group_show_ports) — expand to every *live* value of that
    name (document order), not just the latest one. Values consumed by an
    earlier call are killed by a reassignment (zone_show_members case).
    Returns a list; may be empty."""
    if arg is None:
        return []
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return [arg.value]
    if isinstance(arg, ast.Name):
        vals = live.get(arg.id) or ([consts[arg.id]] if consts.get(arg.id) else [])
        return [v for v in vals if _is_url(v)]
    if isinstance(arg, ast.JoinedStr):  # f-string URL
        parts = []
        for v in arg.values:
            if isinstance(v, ast.Constant):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Name):
                resolved = consts.get(v.value.id)
                parts.append(resolved if _is_url(resolved)
                             else '{' + v.value.id + '}')
        joined = ''.join(parts)
        return [joined] if joined else []
    return []


def _scan(src, consts, calls, live=None, seqs=None, last_use=None):
    """Walk one source chunk, appending (METHOD, url) pairs to `calls`.
    Returns (delegates, client_attrs) detected in this chunk.

    Liveness model (document-order scan): `live`/`seqs` keep every value a
    variable has been assigned plus the calls-count at assignment time;
    `last_use` records the calls-count when a call consumed the variable.
    On reassignment only values added at/after the last use survive, so
    branch-assigned URLs (health_query_data) stay live for a later single
    call site while consumed values die before sequential re-use
    (zone_show_members)."""
    delegates = []
    client_attrs = []
    if live is None:
        live, seqs, last_use = {}, {}, {}

    def _assign_url(name, value):
        consts[name] = value
        kept_v, kept_s = [], []
        for v, s in zip(live.get(name, []), seqs.get(name, [])):
            if s >= last_use.get(name, -1):
                kept_v.append(v)
                kept_s.append(s)
        kept_v.append(value)
        kept_s.append(len(calls))
        live[name] = kept_v
        seqs[name] = kept_s

    def _mark_use(arg):
        if isinstance(arg, ast.Name):
            last_use[arg.id] = len(calls)

    try:
        tree = ast.parse(dedent_like(src))
    except SyntaxError:
        return delegates, client_attrs
    # ast.walk is BFS: assigns may be visited after calls that use them
    # (different nesting depths). Traverse in document order instead so
    # `url = "...; client.post(url, ...)` resolves per-branch correctly.
    nodes = sorted(ast.walk(tree),
                   key=lambda n: (getattr(n, 'lineno', 0), getattr(n, 'col_offset', 0)))
    for node in nodes:
        # collect string assignments (url = "/rest/...", url = f"{base}{path}", ...)
        if isinstance(node, ast.Assign):
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        _assign_url(t.id, node.value.value)
            elif isinstance(node.value, ast.JoinedStr):
                vs = _arg_urls(node.value, consts, live)
                for t in node.targets:
                    if isinstance(t, ast.Name) and vs:
                        _assign_url(t.id, vs[0])
        # plain local call: mapping_view_query(client=client, ...)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id not in delegates:
            delegates.append(node.func.id)
            continue
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        f = node.func
        m = f.attr.lower()
        recv = f.value.id if isinstance(f.value, ast.Name) else None
        arg0 = node.args[0] if node.args else None
        if recv in ('client', 'self', 'requests') and m in VERBS:
            for url in _arg_urls(arg0, consts, live):
                calls.append((m.upper(), url))
            _mark_use(arg0)
        elif recv == 'self' and m == 'request' and arg0 is not None \
                and isinstance(arg0, ast.Constant):
            arg1 = node.args[1] if len(node.args) > 1 else None
            for url in _arg_urls(arg1, consts, live):
                calls.append((str(arg0.value).upper(), url))
            _mark_use(arg1)
        elif recv == 'client' and m not in VERBS and m not in client_attrs:
            client_attrs.append(m)
    return delegates, client_attrs


def extract_apis(func, depth=0, _seen=None):
    """All distinct (METHOD, url) API calls of an action function, following
    intra-module delegation and DMEAPIClient helper methods."""
    if _seen is None:
        _seen = set()
    try:
        src = inspect.getsource(func)
    except (OSError, TypeError):
        return []
    calls = []
    consts = {}
    delegates, client_attrs = _scan(src, consts, calls)
    if depth >= 2:
        return _dedupe(calls)
    # delegation to another function in the same module (skip builtins/helpers)
    for name in delegates:
        sub = func.__globals__.get(name)
        if callable(sub) and getattr(sub, '__module__', None) not in (None, 'builtins') \
                and id(sub) not in _seen:
            _seen.add(id(sub))
            calls.extend(extract_apis(sub, depth + 1, _seen))
    # delegation via client.<attr> -> DMEAPIClient helper method
    if client_attrs:
        from pydme.client import DMEAPIClient
        for attr in client_attrs:
            m = getattr(DMEAPIClient, attr, None)
            if m is None:
                continue
            sub_calls = []
            sub_consts = {}
            try:
                _scan(inspect.getsource(m), sub_consts, sub_calls)
            except (OSError, TypeError):
                continue
            calls.extend(sub_calls)
    return _dedupe(calls)


def _dedupe(calls):
    out = []
    for c in calls:
        if c not in out:
            out.append(c)
    return out


def func_loc(func):
    """Source line count of the function."""
    try:
        lines, _ = inspect.getsourcelines(func)
        return len(lines)
    except (OSError, TypeError):
        return ''


def main():
    data = i18n.load_actions('zh_CN')['topics']
    docs = i18n.load_funcs('zh_CN')
    entries = []
    for topic, tdata in data.items():
        for a in tdata['actions']:
            entries.append((topic, '', a['name'], a['func']))
        for st, sd in tdata['subtopics'].items():
            for a in sd['actions']:
                entries.append((topic, st, f"{st}_{a['name']}", a['func']))

    wb = Workbook()
    ws = wb.active
    ws.title = 'actions'
    ws.append(['topic', 'action', '请求方法', '接口路径', 'loc', 'docstring'])
    for cell in ws[1]:
        cell.font = cell.font.copy(bold=True)

    unresolved = []
    n_rows = 0
    multi = []
    for topic, subtopic, action, func_name in entries:
        func = i18n._resolve_func(topic, func_name)
        method_urls = []
        loc = ''
        if callable(func):
            method_urls = extract_apis(func)
            loc = func_loc(func)
        else:
            unresolved.append(f"{topic}.{action}")
        if not method_urls:
            method_urls = [('', '')]  # keep one row even if no API detected
        elif len(method_urls) > 1:
            multi.append(f"{topic}.{action}: {method_urls}")
        doc = docs.get(f"{topic}.{func_name}")
        doc_lines = len(doc.splitlines()) if doc else 0
        for method, url in method_urls:
            ws.append([topic, action, method, url, loc, doc_lines])
            n_rows += 1

    wb.save(OUT)
    print(f"written: {OUT}  actions={len(entries)} rows={n_rows}")
    if multi:
        print(f"multi-api actions ({len(multi)}):")
        for m in multi:
            print(" ", m)
    if unresolved:
        print("WARNING unresolved funcs:", unresolved)


if __name__ == '__main__':
    main()
