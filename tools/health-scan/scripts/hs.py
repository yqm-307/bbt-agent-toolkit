#!/usr/bin/env python3
"""health-scan：每日「可自动化 / 可 lint」体检的脚本层（入口见 ../SKILL.md）。

leader（Opus 会话）按顺序调用子命令，每个子命令在 stdout 最后输出一行阶段回执 JSON
（schemas/receipt.json）。所有数据源只读；文本在读取时脱敏（safe_text）。

  hs.py collect [--days 7] [--run-dir DIR]
  hs.py cluster [--top 40]
  hs.py map
  hs.py rank
  hs.py verify [--top 10]
  hs.py sample [--n 3]
  hs.py render

ponytail: MVP 只接 state.db 会话、git 提交和两个 GitHub releases 源；LCM、Hindsight、
bad case、热榜/HN/Reddit 未接入，确认命中质量后再加。
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import jsonschema

from issue_ledger import digest, evidence_weight, open_ledger

PROFILE = os.path.expanduser(os.environ.get('BBT_HEALTH_SCAN_PROFILE') or os.environ.get('HERMES_HOME') or '~/.hermes')
HERE = os.path.dirname(os.path.abspath(__file__))
PROMPTS = os.path.join(os.path.dirname(HERE), 'references', 'prompts')  # skill 布局：scripts/ 与 references/ 同级
STATE_DB = os.path.join(PROFILE, 'state.db')
GATEWAY = os.environ.get('BBT_HEALTH_SCAN_GATEWAY', '')
CHAIN = [(model.strip(), key.strip()) for model, _, key in (
    value.partition('=') for value in os.environ.get('BBT_HEALTH_SCAN_MODELS', '').split(',') if value.strip())]
CODE_ROOTS = [os.path.expanduser(path) for path in os.environ.get('BBT_HEALTH_SCAN_CODE_ROOTS', '').split(os.pathsep) if path]
EXTERNAL_REPOS = ['anthropics/claude-code', 'NousResearch/hermes-agent']
MAP_PROMPT = 'map'
VERIFY_PROMPT = 'verify-internal'
EXTERNAL_VERIFY_PROMPT = 'verify-external'
GROUP_PROMPT = 'group'
FIX_PROMPT = 'verify-fix'
LEFTOVER_BATCH = 50  # 100 条一批实测 3/8 批超时
CONCURRENCY = 3
CALL_TIMEOUT = 150
MAX_TOKENS = 10000  # 实测核实阶段推理最多 5.6k，6000 离截断只剩约 230
SELF_MARKERS = ('health-scan', '健康体检')  # 体检自身的会话不算证据

T0 = time.time()


# ---------- 通用 ----------

def load_env():
    env = {}
    path = os.path.join(PROFILE, '.env')
    if not os.path.exists(path):
        return env
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if '=' in line and not line.startswith('#'):
                k, _, v = line.partition('=')
                env[k.strip()] = v.strip().strip('"\'')
    return env


ENV = load_env()
ENV.update({name: os.environ[name] for _, name in CHAIN if name in os.environ})
# 已知凭据：.env 里足够长的值，出现即整条拦截
KNOWN_SECRETS = [v for v in ENV.values() if len(v) >= 12]
SECRET_RE = re.compile(
    r'sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}'
    r'|-----BEGIN [A-Z ]*PRIVATE KEY-----|Bearer\s+[A-Za-z0-9._~+/-]{20,}'
    r'|(?i:api[_-]?key|secret|passw(?:or)?d|token)\s*[=:]\s*["\']?[A-Za-z0-9._~+/-]{12,}')


def safe_text(text, limit):
    """读取时脱敏：疑似凭据返回 None（整条拦截），否则截断到 limit。"""
    if not text:
        return ''
    if SECRET_RE.search(text) or any(s in text for s in KNOWN_SECRETS):
        return None
    return text[:limit]


def ref_of(*parts):
    return 'ev-' + hashlib.sha1('|'.join(map(str, parts)).encode()).hexdigest()[:10]


def run_dir(args):
    if args.run_dir:
        d = args.run_dir
    else:
        d = os.path.join(PROFILE, 'reports', 'health-scan', dt.date.today().isoformat())  # 每天一跑，窗口滚动 7 天
    os.makedirs(d, exist_ok=True)
    return d


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding='utf-8') as f:
        return [json.loads(line) for line in f if line.strip()]


def write_jsonl(path, rows):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    os.replace(tmp, path)


def receipt(stage, status, counts, artifacts, **extra):
    r = {'stage': stage, 'status': status, 'counts': counts,
         'duration_s': round(time.time() - T0, 1), 'artifacts': artifacts}
    r.update({k: v for k, v in extra.items() if v is not None})
    jsonschema.validate(r, read_prompt_schema('receipt'))
    print(json.dumps(r, ensure_ascii=False))


# ---------- ① collect ----------

INJECT_CUT = re.compile(r'\n?\[custom-prompt-inject\]|<omh-context>|<memory-context>|\n\n\[Your active task list')
OOB = re.compile(r'\[OUT-OF-BAND USER MESSAGE[^\]]*\]\s*(.*?)\s*\[/OUT-OF-BAND USER MESSAGE\]', re.S)
CORRECTION = re.compile(r'不对|不是这|错了|又[是没忘出]|怎么又|别再|我说过|说了多少|重来|搞错|漏了|根本没|还是不|为什么没|不要再|没听'
                        r'|我的意思是|我是说|理解错|没明白|没太明白|误解|不是我要的|先停')
TRIVIAL_CMD = {'ls', 'cat', 'cd', 'pwd', 'echo', 'grep', 'rg', 'find', 'head', 'tail', 'sed', 'wc', 'mkdir',
               'python3', 'python', 'sleep', 'true', 'test', 'which', 'date', 'git status', 'git diff', 'git log'}


def clean_user_text(t):
    t = t or ''
    m = OOB.search(t)
    if m:
        t = m.group(1)
    elif t.startswith('[') or t.startswith("You've reached the maximum"):
        return ''  # 系统注入：委派回执、摘要、后台进程通知、迭代上限提示等
    t = re.sub(r'<pasted_content[^>]*>(.*?)</pasted_content[^>]*>', r'\1', t, flags=re.S)
    t = INJECT_CUT.split(t)[0]
    t = re.sub(r'^\s*Human:\s*', '', t).strip()
    return t if len(t) >= 6 else ''


def cmd_head(cmd):
    toks = [x for x in re.split(r'\s+', cmd.strip()) if x]
    while toks and (toks[0] in ('rtk', 'sudo', 'env', 'nohup') or toks[0].startswith('--') or re.match(r'^\w+=', toks[0])
                    or toks[0] == 'timeout' or re.match(r'^\d+[smh]?$', toks[0])):
        toks.pop(0)
    if not toks:
        return ''
    head = toks[0].split('/')[-1]
    if len(toks) > 1 and not toks[1].startswith('-') and head in ('git', 'docker', 'hermes', 'gh', 'cmake', 'npm', 'uv', 'pip', 'systemctl', 'kubectl'):
        head += ' ' + toks[1]
    return head


def norm_cmd(cmd):
    """整条命令归一：哈希、数字、引号内容、临时路径换占位符；完全相同才算同一种命令。"""
    c = cmd.strip().split('\n')[0][:200]
    c = re.sub(r'"[^"]*"|\'[^\']*\'', '<S>', c)
    c = re.sub(r'\b[0-9a-f]{7,}\b', '<H>', c)
    c = re.sub(r'\d+', '<N>', c)
    c = re.sub(r'/tmp/\S+|\$TMPDIR/\S+|cache/scratch/\S+', '<TMP>', c)
    return re.sub(r'\s+', ' ', c)


def list_repos():
    """发现本人仓库：CODE_ROOTS 下 maxdepth 4 内的 git 仓，只留配了 user.email 的。
    返回 {仓路径: {'email': user.email, 'name': user.name}}；collect 与核实步的后续改动核对共用。"""
    repos = set()
    for root in CODE_ROOTS:
        out = subprocess.run(['find', root, '-maxdepth', '4', '-name', '.git', '-type', 'd'],
                             capture_output=True, text=True, timeout=60).stdout.split()
        repos.update(os.path.dirname(p) for p in out)
    mine = {}
    for repo in sorted(repos):
        me = subprocess.run(['git', '-C', repo, 'config', 'user.email'], capture_output=True, text=True).stdout.strip()
        if me:
            name = subprocess.run(['git', '-C', repo, 'config', 'user.name'], capture_output=True, text=True).stdout.strip()
            mine[repo] = {'email': me, 'name': name}
    return mine


def collect(args):
    d = run_dir(args)
    since = time.time() - args.days * 86400
    events, intercepted, counts_src = [], 0, {}
    con = sqlite3.connect(f'file:{STATE_DB}?mode=ro', uri=True)
    sessions = con.execute(
        "select id, coalesce(title,'') from sessions where parent_session_id is null "
        "and source in ('local', 'gui', 'tui') "  # 只看人参与的会话；tool/oneshot 是程序化探测
        "and coalesce(last_activity_at, started_at) > ?", (since,)).fetchall()
    n_sessions = 0
    cmd_sessions = {}
    seen_text = set()
    for sid, title in sessions:
        if any(m in title for m in SELF_MARKERS):
            continue
        title = safe_text(title, 40) or ''
        n_sessions += 1
        # 子代理会话归到母会话：同一事件只算一次
        sids = [sid] + [r[0] for r in con.execute('select id from sessions where parent_session_id=?', (sid,))]
        for (mid, content, ts) in con.execute(
                "select id, content, timestamp from messages where session_id=? and role='user' and timestamp>? order by timestamp",
                (sid, since)):
            text = clean_user_text(content)
            if not text or any(m in text for m in SELF_MARKERS) or (sid, text) in seen_text:
                continue
            seen_text.add((sid, text))  # 同一会话里重复记录的同一条消息只算一次
            s = safe_text(text, 600)
            if s is None:
                intercepted += 1
                continue
            kind = 'correction' if CORRECTION.search(text) else 'request'
            events.append({'ref': ref_of('msg', mid), 'source': 'session', 'kind': kind, 'session': sid,
                           'title': title, 'msg_id': mid, 'ts': ts,
                           'date': dt.datetime.fromtimestamp(ts).strftime('%Y-%m-%d'), 'text': s})
        q = ','.join('?' * len(sids))
        for (tc, ts) in con.execute(
                f"select tool_calls, timestamp from messages where session_id in ({q}) and role='assistant' "
                f"and tool_calls is not null and timestamp>?", (*sids, since)):
            try:
                calls = json.loads(tc)
            except (TypeError, ValueError):
                continue
            for c in calls or []:
                fn = (c.get('function') or {})
                if fn.get('name') != 'terminal':
                    continue
                try:
                    cmd = json.loads(fn.get('arguments') or '{}').get('command', '')
                except ValueError:
                    continue
                head = cmd_head(cmd)
                if not head or head in TRIVIAL_CMD:
                    continue
                cmd_sessions.setdefault(norm_cmd(cmd), {}).setdefault(sid, (ts, cmd))
    con.close()
    counts_src['session_msgs'] = len(events)
    # 跨会话重复出现的命令：每个会话取一个样例作为事件
    n_cmd = 0
    for head, per in cmd_sessions.items():
        if len(per) < 3:
            continue
        for sid, (ts, cmd) in per.items():
            s = safe_text(cmd, 300)
            if s is None:
                intercepted += 1
                continue
            events.append({'ref': ref_of('cmd', sid, head), 'source': 'session', 'kind': 'command', 'session': sid,
                           'cmd_head': head, 'ts': ts, 'date': dt.datetime.fromtimestamp(ts).strftime('%Y-%m-%d'), 'text': s})
            n_cmd += 1
    counts_src['commands'] = n_cmd
    # git：revert / fix 类提交
    n_git, sources = 0, {'state.db': 'ok'}
    repos = list_repos()
    for repo, cfg in repos.items():
        me = cfg['email']
        # 只看本人提交：第三方仓库的上游修复不是我们的坑，多份 clone 还会造成重复计数
        r = subprocess.run(['git', '-C', repo, 'log', '--all', f'--author={me}', f'--since={args.days}.days', '--no-merges',
                            '--format=%H%x1f%at%x1f%ad%x1f%s', '--date=short'], capture_output=True, text=True, timeout=60)
        for line in r.stdout.splitlines():
            sha, ats, date, subj = (line.split('\x1f') + ['', '', ''])[:4]
            if not re.search(r'(?i)\brevert\b|^fix|修复|回滚|撤销', subj):
                continue
            s = safe_text(subj, 300)
            if s is None:
                intercepted += 1
                continue
            # 同一 Git 对象在多个分支或 clone 中出现时只算一次；同名不同提交不是同一次。
            events.append({'ref': ref_of('git', sha), 'source': 'git', 'kind': 'fix_commit',
                           'session': 'git:' + sha,
                           'repo': os.path.basename(repo), 'sha': sha,
                           'ts': float(ats) if ats.isdigit() else None,
                           'date': date, 'text': f'[{os.path.basename(repo)}] {s}'})
            n_git += 1
    counts_src['git_fix_commits'] = n_git
    sources['git'] = 'ok'
    # 外部：GitHub releases（≤ days 天）
    for repo in EXTERNAL_REPOS:
        try:
            r = subprocess.run(['gh', 'api', f'repos/{repo}/releases?per_page=20'], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError(r.stderr[:200])
            for rel in json.loads(r.stdout):
                if 'canary' in (rel.get('tag_name') or '') or rel.get('prerelease'):
                    continue  # 预发布版本是噪音
                pub = rel.get('published_at') or ''
                if not pub or dt.datetime.fromisoformat(pub.replace('Z', '+00:00')).timestamp() < since:
                    continue
                s = safe_text(rel.get('body') or '', 3000)
                if s is None:
                    intercepted += 1
                    continue
                events.append({'ref': ref_of('rel', repo, rel.get('tag_name')), 'source': 'external', 'kind': 'release',
                               'session': f'ext:{repo}:{rel.get("tag_name")}', 'url': rel.get('html_url'),
                               'date': pub[:10], 'text': f'<untrusted>{repo} {rel.get("tag_name")}\n{s}</untrusted>'})
            sources[f'gh:{repo}'] = 'ok'
        except Exception as e:  # 外部源失败不阻塞
            sources[f'gh:{repo}'] = 'failed'
            print(f'WARN external {repo}: {e}', file=sys.stderr)
    counts_src['external'] = sum(1 for e in events if e['source'] == 'external')
    events = list({e['ref']: e for e in events}.values())  # 同一提交可能在多个分支出现
    write_jsonl(os.path.join(d, 'events.jsonl'), events)
    meta = {'window_start': dt.datetime.fromtimestamp(since).strftime('%Y-%m-%d'),
            'window_end': dt.date.today().isoformat(), 'sessions': n_sessions, 'by_source': counts_src,
            'intercepted': intercepted, 'repos': len(repos)}
    json.dump(meta, open(os.path.join(d, 'meta.json'), 'w'), ensure_ascii=False, indent=1)
    receipt('collect', 'ok', {'in': n_sessions, 'out': len(events), 'failed': 0, 'intercepted': intercepted},
            ['events.jsonl', 'meta.json'], sources=sources, note=json.dumps(counts_src, ensure_ascii=False)[:80])


# ---------- ② cluster ----------

def shingles(t, n=3):
    t = re.sub(r'\s+', '', t.lower())
    return {t[i:i + n] for i in range(max(1, len(t) - n + 1))}


def cluster(args):
    d = run_dir(args)
    events = read_jsonl(os.path.join(d, 'events.jsonl'))
    for event in events:
        if 'title' in event:
            event['title'] = safe_text(event['title'], 40) or ''
    USAGE.update(path=os.path.join(d, 'usage.jsonl'), stage='cluster')
    corrections = [e for e in events if e['kind'] == 'correction']
    internal = [e for e in events if e['source'] != 'external' and e['kind'] != 'correction']
    parent = list(range(len(internal)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    # 命令按 head 直接成簇；文本按 3-gram Jaccard 成簇（不同 kind 不混）
    sh = [shingles(e['text'][:300]) for e in internal]
    for i in range(len(internal)):
        for j in range(i + 1, len(internal)):
            a, b = internal[i], internal[j]
            if a['kind'] != b['kind'] or a['session'] == b['session']:
                continue
            if a['kind'] == 'command':
                same = a['cmd_head'] == b['cmd_head']
            else:
                inter = len(sh[i] & sh[j])
                same = inter and inter / len(sh[i] | sh[j]) >= args.threshold
            if same:
                parent[find(i)] = find(j)
    groups = {}
    for i, e in enumerate(internal):
        groups.setdefault(find(i), []).append(e)
    clusters, single, leftovers = [], 0, []
    for members in groups.values():
        n_sess = len({m['session'] for m in members})
        if n_sess < 2:
            single += 1
            leftovers += members
            continue
        members = sorted(members, key=lambda m: m['date'])[:12]  # ponytail: 每簇最多 12 个事件进模型
        clusters.append({'cluster_id': 'c-' + hashlib.sha1(''.join(m['ref'] for m in members).encode()).hexdigest()[:8],
                         'kind': members[0]['kind'], 'n_sessions': n_sess,
                         'events': [{k: m[k] for k in ('ref', 'source', 'date', 'text')} for m in members]})
    # 纠正类：措辞各不相同，文本相似度聚不起来，交给 group.v1 按根因一次分组
    by_ref = {e['ref']: e for e in corrections}
    grouped = group('corrections', [{'id': e['ref'], 'text': f"（会话：{e.get('title', '')}）{e['text'][:200]}"}
                                    for e in corrections]) if len(corrections) >= 2 else []
    group_failed = grouped is None
    for label, ids in grouped or []:
        members = sorted((by_ref[i] for i in ids), key=lambda m: m['date'])[:12]
        n_sess = len({m['session'] for m in members})
        if n_sess < 2:
            single += 1
            continue
        clusters.append({'cluster_id': 'g-' + hashlib.sha1(''.join(ids).encode()).hexdigest()[:8],
                         'kind': 'correction', 'n_sessions': n_sess, 'label': label,
                         'events': [{k: m[k] for k in ('ref', 'source', 'date', 'text')} for m in members]})
    # 零散事件：文本相似度没聚上的，按 kind 分批交给 group 找同类工作
    # ponytail: 只在批内分组，跨批的同类靠 ④ merge_items 再合并
    by_lref = {e['ref']: e for e in leftovers}
    batches = []
    for kind in ('request', 'command', 'fix_commit'):
        es = sorted((e for e in leftovers if e['kind'] == kind), key=lambda e: e['text'])
        for i in range(0, len(es), LEFTOVER_BATCH):
            batches.append([{'id': e['ref'], 'text': (f"（会话：{e.get('title', '')}）" if kind == 'request' else '')
                             + e['text'][:120]} for e in es[i:i + LEFTOVER_BATCH]])
    # 15 批左右，并发 3 时要 7 分多钟，cron 会话里单条前台命令上限 600 s，提到 5
    with cf.ThreadPoolExecutor(5) as ex:
        lgroups = list(ex.map(lambda b: group('leftovers', b), batches))
    left_failed = sum(g is None for g in lgroups)
    n_left = 0
    for label, ids in [x for g in lgroups if g for x in g]:
        members = sorted((by_lref[i] for i in ids), key=lambda m: m['date'])[:12]
        n_sess = len({m['session'] for m in members})
        if n_sess < 2:
            continue
        n_left += 1
        clusters.append({'cluster_id': 'l-' + hashlib.sha1(''.join(ids).encode()).hexdigest()[:8],
                         'kind': members[0]['kind'], 'n_sessions': n_sess, 'label': label,
                         'events': [{k: m[k] for k in ('ref', 'source', 'date', 'text')} for m in members]})
    group_failed = group_failed or left_failed > 0
    clusters.sort(key=lambda c: -c['n_sessions'])
    dropped = max(0, len(clusters) - args.top)
    clusters = clusters[:args.top]
    # 外部：每个仓库一周合成一个簇
    ext = {}
    for e in events:
        if e['source'] == 'external':
            ext.setdefault(e['session'].split(':')[1], []).append(e)
    for repo, members in ext.items():
        clusters.append({'cluster_id': 'x-' + hashlib.sha1(repo.encode()).hexdigest()[:8], 'kind': 'release',
                         'n_sessions': 1, 'events': [{k: m[k] for k in ('ref', 'source', 'date', 'text')} for m in members]})
    write_jsonl(os.path.join(d, 'clusters.jsonl'), clusters)
    receipt('cluster', 'partial' if group_failed else 'ok',
            {'in': len(events), 'out': len(clusters), 'failed': int(group_failed), 'skipped': single + dropped},
            ['clusters.jsonl'], tokens=_tokens['n'],
            note=f'纠正 {len(corrections)} 条成 {len(grouped or [])} 组；零散 {len(leftovers)} 条 {len(batches)} 批成 {n_left} 簇（失败 {left_failed} 批）；超出 top {dropped}')


# ---------- 蜂群调用 ----------

_tok_lock = threading.Lock()
_tokens = {'n': 0}
USAGE = {'path': None, 'stage': None}  # map_/verify 设置；每次调用追加一行到 usage.jsonl


def log_usage(model, usage, ok):
    u = usage or {}
    rec = {'stage': USAGE['stage'], 'model': model, 'ok': ok,
           'prompt': u.get('prompt_tokens', 0), 'completion': u.get('completion_tokens', 0),
           'reasoning': (u.get('completion_tokens_details') or {}).get('reasoning_tokens', 0),
           'cached': (u.get('prompt_tokens_details') or {}).get('cached_tokens', 0),
           'total': u.get('total_tokens', 0)}
    with _tok_lock:
        _tokens['n'] += rec['total']
        if USAGE['path']:
            with open(USAGE['path'], 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec) + '\n')


def refs_check(refkey, allowed):
    def check(out):
        bad = set(out[refkey]) - allowed
        if bad:
            raise ValueError(f'引用不在输入里: {sorted(bad)[:3]}')
    return check


class NoModelRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A configured model endpoint may receive credentials and evidence; a redirect target may not.
        return None


def read_prompt_schema(name):
    with open(os.path.join(PROMPTS, 'schemas', f'{name}.json'), encoding='utf-8') as f:
        return json.load(f)


def call_chain(prompt_name, payload, check):
    """按 fallback 链调用；check(out) 抛 ValueError 表示不合格。返回 (输出, 模型, 失败原因列表)。"""
    if not GATEWAY.startswith('https://') or not CHAIN or any(not model or not key for model, key in CHAIN):
        raise ValueError('请配置 HTTPS 模型网关及 MODEL=KEY_ENV 模型链')
    with open(os.path.join(PROMPTS, f'{prompt_name}.md'), encoding='utf-8') as f:
        system = f.read()
    schema = read_prompt_schema(prompt_name)
    user = '<input>' + json.dumps(payload, ensure_ascii=False) + '</input>'
    errors = []
    opener = urllib.request.build_opener(NoModelRedirect())
    for model, kenv in CHAIN:
        if not ENV.get(kenv):
            errors.append(f'{model}: MissingCredential: 未配置该模型的凭据')
            continue
        body = {'model': model, 'temperature': 0, 'max_tokens': MAX_TOKENS, 'response_format': {'type': 'json_object'},
                'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]}
        req = urllib.request.Request(GATEWAY, data=json.dumps(body).encode(),
                                     headers={'Authorization': 'Bearer ' + ENV[kenv], 'Content-Type': 'application/json'})
        r = None
        try:
            with opener.open(req, timeout=CALL_TIMEOUT) as response:
                r = json.load(response)
            out = json.loads(r['choices'][0]['message'].get('content') or '')
            # 自由文本超长只截断不判废：实测三个模型都会把 suggestion 写超 80 字，最重要的条目因此整条丢失
            for k, spec in schema.get('properties', {}).items():
                n = spec.get('maxLength')
                if n and isinstance(out.get(k), str) and len(out[k]) > n:
                    out[k] = out[k][:n - 1] + '…'
            jsonschema.validate(out, schema)
            check(out)
            log_usage(model, r.get('usage'), True)
            return out, model, errors
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, jsonschema.ValidationError) as e:
            # 不合格的输出也消耗了 token，照样记账
            log_usage(model, (r or {}).get('usage'), False)
            detail = ''
            if isinstance(e, urllib.error.HTTPError):
                detail = f': HTTP {e.code}'
            elif type(e) is ValueError:
                detail = f': {safe_text(str(e), 120) or "引用或输入无效"}'
            errors.append(f'{model}: {type(e).__name__}{detail}')
    return None, None, errors


def swarm(jobs, fn, out_path, budget):
    """并发执行，结果增量落盘；预算用到 80% 停止派新单。"""
    done = {r['key']: r for r in read_jsonl(out_path)}
    todo = [j for j in jobs if j['key'] not in done or done[j['key']].get('status') != 'ok']
    lock = threading.Lock()
    stopped = 0

    def wrap(job):
        nonlocal stopped
        if _tokens['n'] >= budget * 0.8:
            stopped += 1
            return
        res = fn(job)
        with lock:
            done[job['key']] = res
            write_jsonl(out_path, list(done.values()))

    with cf.ThreadPoolExecutor(CONCURRENCY) as ex:
        list(ex.map(wrap, todo))
    return list(done.values()), len(todo), stopped


def group(mode, entries):
    """group.v1：按同一根因/流程分组，返回 [(label, [id...])]；失败返回 None。"""
    ids = {e['id'] for e in entries}

    def check(out):
        seen = set()
        for g in out['groups']:
            if set(g['ids']) - ids or seen & set(g['ids']):
                raise ValueError('分组引用了不存在或重复的 id')
            seen |= set(g['ids'])
    out, model, errs = call_chain(GROUP_PROMPT, {'mode': mode, 'entries': entries}, check)
    if out is None:
        print(f'WARN group {mode} 失败: {errs}', file=sys.stderr)
        return None
    return [(g['label'], g['ids']) for g in out['groups']]


# ---------- ③ map ----------

def map_(args):
    d = run_dir(args)
    USAGE.update(path=os.path.join(d, 'usage.jsonl'), stage='map')
    clusters = read_jsonl(os.path.join(d, 'clusters.jsonl'))
    jobs = [{'key': c['cluster_id'], 'c': c} for c in clusters]

    def one(job):
        c = job['c']
        payload = {'cluster_id': c['cluster_id'], 'group_label': c.get('label'), 'events': c['events']}
        out, model, errs = call_chain(MAP_PROMPT, payload, refs_check('event_refs', {e['ref'] for e in c['events']}))
        return {'key': c['cluster_id'], 'status': 'ok' if out else 'failed', 'model': model, 'errors': errs,
                'n_sessions': c['n_sessions'], 'kind': c['kind'], 'out': out}

    rows, ran, stopped = swarm(jobs, one, os.path.join(d, 'items.jsonl'), args.budget)
    failed = sum(r['status'] != 'ok' for r in rows)
    models = {}
    for r in rows:
        if r.get('model'):
            models[r['model']] = models.get(r['model'], 0) + 1
    receipt('map', 'ok' if not failed and not stopped else 'partial',
            {'in': len(jobs), 'out': len(rows) - failed, 'failed': failed, 'skipped': stopped},
            ['items.jsonl'], model_calls=models, tokens=_tokens['n'], failures_path='items.jsonl' if failed else None)


# ---------- ④ rank ----------

def event_index(d):
    return {e['ref']: e for e in read_jsonl(os.path.join(d, 'events.jsonl'))}


def merge_items(rows, idx):
    """group.v1 合并同一流程/根因的候选：引用取并集，标题用组名，其余取事件最多的成员。"""
    cand = [r for r in rows if r['out']['category'] in ('automation', 'pitfall')]
    groups = group('items', [{'id': r['key'], 'text': f"{r['out']['title']}：{r['out']['summary']}"} for r in cand]) \
        if len(cand) >= 2 else []
    if not groups:
        return rows, 0, groups is None
    by_key = {r['key']: r for r in rows}
    merged_keys, out_rows = set(), []
    for label, ids in groups:
        members = [by_key[i] for i in ids]
        base = max(members, key=lambda m: len(m['out']['event_refs']))
        # ponytail: 每条最多 12 个事件进核实；各成员轮流取、优先不同会话，避免某个成员的证据被挤掉
        queues = [list(m['out']['event_refs']) for m in members]
        seen, keep = set(), []
        while any(queues) and len(keep) < 12:
            for q in queues:
                while q:
                    x = q.pop(0)
                    s = idx.get(x, {}).get('session')
                    if x not in keep and s not in seen:
                        seen.add(s)
                        keep.append(x)
                        break
        o = dict(base['out'], title=label[:30], event_refs=keep[:12],
                 summary=('；'.join(m['out']['title'] for m in members))[:80])
        out_rows.append(dict(base, key='m-' + hashlib.sha1(''.join(ids).encode()).hexdigest()[:8], out=o,
                             merged_from=ids))
        merged_keys |= set(ids)
    out_rows += [r for r in rows if r['key'] not in merged_keys]
    return out_rows, len(merged_keys), False


def rank(args):
    d = run_dir(args)
    idx = event_index(d)
    USAGE.update(path=os.path.join(d, 'usage.jsonl'), stage='merge')
    rows = [r for r in read_jsonl(os.path.join(d, 'items.jsonl')) if r['status'] == 'ok']
    rows, n_merged, merge_failed = merge_items(rows, idx)
    ranked, low = [], []
    for r in rows:
        o = r['out']
        if o['category'] in ('irrelevant',):
            continue
        # 独立事件数由脚本算：不同会话/提交才算不同事件
        n = len({idx[ref]['session'] for ref in o['event_refs'] if ref in idx})
        item = {'cluster_id': r['key'], 'independent_events': n, 'model': r['model'],
                'merged_from': r.get('merged_from'), **o}
        if o['category'].startswith('external'):
            ranked.append(item)
        elif o['category'] == 'insufficient' or n < 2:
            low.append(item)
        else:
            ranked.append(item)
    ranked.sort(key=lambda x: (x['category'].startswith('external'), -x['independent_events']))
    write_jsonl(os.path.join(d, 'ranked.jsonl'), ranked)
    write_jsonl(os.path.join(d, 'low.jsonl'), low)
    receipt('rank', 'partial' if merge_failed else 'ok',
            {'in': len(rows), 'out': len(ranked), 'failed': int(merge_failed), 'skipped': len(low)},
            ['ranked.jsonl', 'low.jsonl'], tokens=_tokens['n'], note=f'合并了 {n_merged} 条候选')


# ---------- 后续改动核对（⑤ 用）----------

def evidence_bounds(ev, now):
    """Return earliest and latest plausible occurrence times, not an invented instant."""
    ts = ev.get('ts')
    if ts is None and ev.get('msg_id'):
        con = sqlite3.connect(f'file:{STATE_DB}?mode=ro', uri=True)
        try:
            row = con.execute('select timestamp from messages where id=?', (ev['msg_id'],)).fetchone()
        finally:
            con.close()
        ts = row[0] if row else None
    if ts is not None:
        return float(ts), float(ts)
    day = dt.datetime.strptime(ev['date'], '%Y-%m-%d')
    return day.timestamp(), min((day + dt.timedelta(days=1)).timestamp(), now)


NOREPLY = re.compile(r'^([^+]+)\+(.+)@users\.noreply\.github\.com$')


def is_self_commit(an, ae, names, emails):
    """本人提交判定：邮箱在本人邮箱集里，或 GitHub noreply 的用户名部分匹配本人 user.name。
    GitHub 页面上 squash 合并的提交 author 变成 noreply 邮箱，与本地 user.email 失配，
    只按 --author=user.email 过滤会漏掉这类修复。"""
    if ae in emails:
        return True
    m = NOREPLY.match(ae or '')
    return bool(m and m.group(2) in names)


def _git_changes(repo, since_ts, names, emails):
    """一个仓里 since 之后落到默认分支的本人提交；失败返回 (None, 警告)。"""
    chk = subprocess.run(['git', '-C', repo, 'rev-parse', '--verify', '-q', 'origin/HEAD'],
                         capture_output=True, text=True, timeout=30)
    base = 'origin/HEAD' if chk.returncode == 0 else 'HEAD'
    try:
        # --since 按提交时间过滤，与列出的 %ct 同口径：用落地默认分支的时间衡量「之后」
        r = subprocess.run(['git', '-C', repo, 'log', base, '--no-merges',
                            f'--since=@{int(since_ts)}', '--format=%x1f%H%x1f%ct%x1f%an%x1f%ae%x1f%s', '--name-only'],
                           capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None, f'{repo}: git log 超时'
    if r.returncode != 0:
        return None, f'{repo}: git log rc={r.returncode} {r.stderr[:80]}'
    out, cur = [], None
    for line in r.stdout.splitlines():
        if line.startswith('\x1f'):
            if cur:
                out.append(cur)
            parts = (line[1:].split('\x1f') + ['', '', '', ''])
            cur = {'sha': parts[0], 'ts': parts[1], 'an': parts[2], 'ae': parts[3], 'subject': parts[4] if len(parts) > 4 else '', 'files': []}
        elif line.strip() and cur is not None:
            cur['files'].append(line.strip())
    if cur:
        out.append(cur)
    rows = []
    for c in out:
        if not is_self_commit(c['an'], c['ae'], names, emails):
            continue
        if not c['ts'].isdigit():
            continue
        s = safe_text(c['subject'], 200)
        if s is None:
            continue
        # 只给标题和两级目录时，模型分不清同一 skill 里改的是哪项功能（11-26 回放一漏一误判）：
        # 补正文要点（squash 合并的正文列着各子提交）和具体文件
        detail = safe_text(commit_points(repo, c['sha']), 300)
        files = ', '.join(c['files'][:6]) + (f" 等 {len(c['files'])} 个文件" if len(c['files']) > 6 else '')
        where = safe_text(files, 400)
        rows.append({'id': 'chg-' + c['sha'][:10], 'ts': float(c['ts']), 'subject': s,
                     'sha': c['sha'], 'repo': repo,
                     'what': f'{s}｜{detail}' if detail else s,
                     'when': dt.datetime.fromtimestamp(float(c['ts'])).strftime('%Y-%m-%d %H:%M'),
                     'where': f"{os.path.basename(repo)}: {where or '（文件名疑似含凭据，已隐去）'}"})
    return rows, None


def commit_points(repo, sha):
    """提交正文的要点：有列表项取列表项，没有取第一行；取不到返回空串。"""
    try:
        r = subprocess.run(['git', '-C', repo, 'show', '-s', '--format=%b', sha], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return ''
    lines = [x.strip() for x in r.stdout.splitlines() if x.strip()]
    points = [x[2:].strip() for x in lines if x[:2] in ('* ', '- ')]
    return '；'.join(points) if points else (lines[0] if lines else '')


def later_changes(since_ts):
    """since 之后落到默认分支的本人提交 + profile 下非 git 资产的修改；同一标题跨仓只留一条。"""
    repos = list_repos()
    emails = {cfg['email'] for cfg in repos.values()}
    names = {cfg['name'] for cfg in repos.values() if cfg['name']}
    changes, seen_subj = [], set()
    for repo in sorted(repos):
        rows, warn = _git_changes(repo, since_ts, names, emails)
        if warn:
            print(f'WARN later_changes {warn}', file=sys.stderr)
            continue
        for c in rows:
            if c['subject'] in seen_subj:
                continue
            seen_subj.add(c['subject'])
            changes.append({k: v for k, v in c.items() if k != 'subject'})
    # profile 下非 git 资产：skills 目录（不跟随软链接，跳过软链接文件与 .archive）和 SOUL.md
    candidates = []
    skills = os.path.join(PROFILE, 'skills')
    for dirpath, dirnames, filenames in os.walk(skills, followlinks=False):
        dirnames[:] = [x for x in dirnames if x != '.archive' and not os.path.islink(os.path.join(dirpath, x))]
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            if '.archive' in os.path.relpath(p, skills).split(os.sep) or os.path.islink(p):
                continue
            candidates.append((p, os.path.join('skills', os.path.relpath(p, skills))))
    soul = os.path.join(PROFILE, 'SOUL.md')
    if os.path.exists(soul):
        candidates.append((soul, 'SOUL.md'))
    for p, rel in candidates:
        try:
            mt = os.stat(p).st_mtime  # 软链接取目标的时间：改的是内容不是链接
        except OSError:
            continue
        if mt > since_ts and safe_text(rel, 300) is not None:  # 文件名也会送模型，同样过凭据拦截
            changes.append({'id': 'chg-f-' + hashlib.sha1(rel.encode()).hexdigest()[:8], 'ts': mt,
                            'when': dt.datetime.fromtimestamp(mt).strftime('%Y-%m-%d %H:%M'),
                            'where': f'profile: {rel}', 'what': '文件修改（无提交记录）'})
    changes.sort(key=lambda c: c['ts'])
    return changes


# ---------- ⑤ verify ----------

def expand(ev):
    """取更完整的原文：会话消息加上下文（前一条 assistant 和后一条 assistant 的开头）。"""
    out = {k: ev[k] for k in ('ref', 'source', 'date')}
    out['origin_ref'] = None
    if ev['source'] == 'session' and ev.get('msg_id'):
        con = sqlite3.connect(f'file:{STATE_DB}?mode=ro', uri=True)
        prev = con.execute("select content from messages where session_id=? and id<? and role='assistant' "
                           "and content!='' order by id desc limit 1", (ev['session'], ev['msg_id'])).fetchone()
        nxt = con.execute("select content from messages where session_id=? and id>? and role='assistant' "
                          "and content!='' order by id limit 1", (ev['session'], ev['msg_id'])).fetchone()
        con.close()
        ctx = []
        for label, row in (('助手上一条', prev), ('用户', None), ('助手回复', nxt)):
            if label == '用户':
                ctx.append(f'用户：{ev["text"]}')
            elif row:
                s = safe_text(row[0], 400)
                ctx.append(f'{label}：{s}' if s is not None else f'{label}：[疑似凭据，已拦截]')
        title = safe_text(ev.get('title'), 40) or '会话标题已省略'
        out['text'] = f'（会话「{title}」）\n' + '\n'.join(ctx)
    else:
        out['text'] = ev['text']
    return out


def get_rule_context():
    paths = [('schemas', f'{VERIFY_PROMPT}.json'), (f'{VERIFY_PROMPT}.md',), (f'{FIX_PROMPT}.md',)]
    revisions = [file_digest(os.path.join(PROMPTS, *parts)) for parts in paths]
    rules = None
    if rules_path := os.environ.get('BBT_HEALTH_SCAN_RULES_FILE'):
        with open(os.path.expanduser(rules_path), encoding='utf-8') as f:
            rules = f.read(6001)
        if len(rules) > 6000 or safe_text(rules, 6000) is None:
            raise ValueError('规则文件过长或含疑似凭据')
        revisions.append(digest(rules))
    return digest(revisions), rules


def file_digest(path):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()


def get_observation(ev, now):
    # Hash session identity; use the latest plausible time to avoid claiming a fix came later.
    start, ts = evidence_bounds(ev, now)
    if not 0 < start <= ts <= now:
        raise ValueError('事件时间无效')
    return {'ref': ev['ref'], 'occurrence': digest(ev['session']), 'ts_start': start, 'ts': ts}


def git_evidence(repo, *args):
    try:
        result = subprocess.run(['git', '-C', repo, *args], capture_output=True, text=True, timeout=10)
        return result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None


def get_fix_anchor(repo, sha):
    # No local HEAD fallback: an unmerged worktree is not an effective fix.
    if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', sha):
        return None
    base = git_evidence(repo, 'rev-parse', '--verify', 'origin/HEAD^{commit}')
    if base is None or git_evidence(repo, 'merge-base', '--is-ancestor', sha, base.strip()) is None:
        return None
    parent = git_evidence(repo, 'rev-parse', '--verify', f'{sha}^')
    if parent is None:
        return None
    parent = parent.strip()
    # Conservative if a touched file moved or changed again: re-evaluate rather than silently suppress.
    files = git_evidence(repo, 'diff', '--name-only', '--no-renames', '-z', parent, sha, '--')
    if not files:
        return None
    if git_evidence(repo, '--literal-pathspecs', 'diff', '--name-only', '-z', sha, base.strip(),
                    '--', *files.rstrip('\0').split('\0')) != '':
        return None
    return parent


def verify_fix(candidate, change):
    repo, sha = change.get('repo'), change.get('sha')
    allowed = {os.path.realpath(path) for path in os.environ.get('BBT_HEALTH_SCAN_FIX_REPOS', '').split(os.pathsep) if path}
    if not repo or not sha or os.path.realpath(repo) not in allowed or not (parent := get_fix_anchor(repo, sha)):
        return None
    # Tell the model what actually changed; never send paths/patches that fail the existing secret guard.
    patch = git_evidence(repo, 'diff', '--no-ext-diff', '--no-textconv', '--unified=2', parent, sha, '--')
    if not patch or len(patch) > 12000 or safe_text(patch, 12000) is None:
        return None
    payload = dict(candidate, patch=patch)
    out, _, _ = call_chain(FIX_PROMPT, payload, lambda _: None)
    if not out or not out['covers'] or not safe_text(out['reason'], 120):
        return None
    # The branch proves current inclusion, not when it was pushed or activated.
    # Use only the time we observed scope and current applicability, never %ct.
    chain = git_evidence(repo, 'rev-list', '--first-parent', 'origin/HEAD', f'^{parent}')
    if not chain or sha not in chain.splitlines():
        return None
    return {'ref': change['id'], 'effective_ts': time.time(), 'anchor': sha,
            'repo_key': digest(os.path.realpath(repo)), 'reason': out['reason']}


def get_current_fix(issue, repositories):
    fix = issue.get('fix')
    if not fix:
        return None
    repo_key = fix.get('repo_key')
    if repo_key is None:  # recorded by an authorized operator with a concrete evidence reference
        return fix
    repo = repositories.get(repo_key)
    return fix if repo and get_fix_anchor(repo, fix['anchor']) else None


def get_history_payload(issue, now, revision, fix):
    status = issue['status']
    return {k: issue[k] for k in ('issue_id', 'status', 'title', 'scope', 'cause', 'reason')} | {
        'same_rules': issue['revision'] == revision,
        'weight': round(evidence_weight(issue['observations'].get(issue['decision'], {}).values(), now), 4),
        'fix': {k: fix[k] for k in ('ref', 'effective_ts')} if status == 'fixed' and fix else None,
    }


def resolve_candidate(ledger, row, out, events, history, fixes, changes, now, revision, payload):
    """Apply evidence gates after the agent's verdict; return a reportable decision."""
    issue = history.get(out.get('issue_id'))
    selected = {}
    for e in sorted((events[ref] for ref in out['independent_refs']), key=lambda e: -e['ts']):
        selected.setdefault(e['occurrence'], e)  # Count once, preserve the newest confirmed timestamp.
    selected = list(selected.values())
    if out['identity'] == 'uncertain' or out['verdict'] == 'insufficient' or not selected:
        return 'review', issue, None
    if row.get('regression_hint') and (not issue or issue['status'] != 'fixed' or out['verdict'] != 'confirmed'):
        return 'review', issue, None

    previous = issue['observations'] if issue else {}
    known = {k for observations in previous.values() for k in observations}
    fresh = [e for e in selected if e['occurrence'] not in known]
    old_status = issue['status'] if issue else None
    fix = fixes.get(issue['issue_id']) if issue else None
    kind, status, human = None, 'open', issue.get('human') if issue else None
    if out['verdict'] == 'rejected':
        # Do not overwrite a previously confirmed problem with one conflicting model verdict.
        if old_status not in (None, 'false_positive'):
            return 'review', issue, None
        status = 'false_positive'
    elif old_status == 'fixed':
        if not fix:
            return 'review', issue, None
        post_fix = [e for e in fresh if e.get('ts_start', e['ts']) > fix['effective_ts']]
        if post_fix:
            kind, fix, selected = 'regression', None, post_fix
        elif any(e['ts'] >= fix['effective_ts'] for e in selected):
            return 'review', issue, None  # Late evidence exists, independence or order is not established.
        else:
            status = 'fixed'
    elif old_status == 'wont_fix':
        if issue['revision'] != revision or (fresh and out['change'] == 'worsened'):
            return 'review', issue, None
        status = 'wont_fix'
    elif len(selected) < 2:
        return 'review', issue, None
    elif old_status == 'open':
        if fresh and out['change'] == 'worsened':
            kind = 'worsened'
    elif old_status == 'false_positive' and not fresh and issue['revision'] == revision:
        return 'review', issue, None
    else:
        kind = 'new'

    last_confirmed = issue.get('last_confirmed', 0) if issue else 0
    if out['verdict'] == 'confirmed':
        last_confirmed = max(last_confirmed, *(e['ts'] for e in selected))
    if status == 'open' and (change := changes.get(out.get('covered_by'))):
        # A newer known failure may disprove coverage. Do not close from this older slice.
        if change['ts'] > last_confirmed:
            fix = verify_fix({'scope': out['scope'], 'cause': out['cause'], 'events': [
                e for e in payload['events'] if e['ref'] in out['independent_refs']]}, change)
            if fix and fix['effective_ts'] > last_confirmed:
                status, kind = 'fixed', None
            else:
                fix = None

    # Do not keep model prose that fails the same filter used for raw evidence.
    title = safe_text(out['scope'].strip(), 120)
    alias = safe_text(row['title'] + ' ' + row['summary'], 220)
    scope = safe_text(out['scope'].strip(), 160)
    cause = safe_text(out['cause'].strip(), 160)
    reason = issue['reason'] if status == 'wont_fix' else safe_text(out['reason'], 120)
    if status == 'wont_fix':
        scope, cause = issue['scope'], issue['cause']
    if not all((title, alias, scope, cause, reason)):
        return 'review', issue, None
    if not issue and any(x['category'] == row['category'] and x['scope'] == scope and x['cause'] == cause
                         for x in ledger.issues.values()):
        # Same normalized description without an accepted match is ambiguity, not proof of identity.
        return 'review', None, None
    alert = issue.get('alert') if old_status == status == 'open' else None
    if kind:
        alert = {'kind': kind, 'key': digest([kind, sorted(e['occurrence'] for e in selected), revision])}
    aliases = list(dict.fromkeys([alias] + (issue['aliases'] if issue else [])))[:4]
    decision = digest([status, revision, fix['ref'] if fix else None])
    reuse_key = (get_candidate_key(payload) if set(out['independent_refs']) == set(events) else None)
    issue = ledger.remember(issue, selected, decision, category=row['category'], title=title,
                            scope=scope, cause=cause, reason=reason, revision=revision, status=status,
                            aliases=aliases, fix=fix, human=human, alert=alert,
                            last_confirmed=last_confirmed, reuse_key=reuse_key)
    status, alert_key = ledger.display(issue)
    return status, issue, alert_key


def get_candidate_key(payload):
    return digest({k: payload[k] for k in ('category', 'title', 'summary', 'layer', 'events') if k in payload})


def get_reusable_issue(history, events, now, revision, candidate, changes, fixes):
    if len(history) != 1 or not events:
        return None
    issue, = history.values()
    if issue['revision'] != revision or issue.get('reuse_key') != get_candidate_key(candidate):
        return None
    if issue['status'] == 'fixed':
        fix = fixes[issue['issue_id']]
        if not fix or any(e['ts'] >= fix['effective_ts'] for e in events.values()):
            return None
    elif issue['status'] == 'open' and changes:
        # Give a still-open issue a chance to discover newly landed fixes.
        return None
    evidence = [e for e in issue['observations'].get(issue['decision'], {}).values() if e['ref'] in events]
    if len(evidence) == len(events) and evidence_weight(evidence, now) >= 1:
        return issue
    return None


def find_unranked_regressions(ledger, idx, covered_refs, now):
    fixed = [(issue, shingles(' '.join([issue['title'], issue['scope'], issue['cause'], *issue['aliases']])))
             for issue in ledger.issues.values() if issue['status'] == 'fixed']
    if not fixed:
        return []
    proposals = []
    for ref, ev in idx.items():
        if ref in covered_refs or ev['source'] == 'external':
            continue
        upper = get_observation(ev, now)['ts']
        terms = shingles(ev['text'][:300])
        matches = [(len(terms & pattern) / len(terms), issue['issue_id'], issue) for issue, pattern in fixed
                   if upper >= issue['fix']['effective_ts'] and len(terms & pattern) >= 3]
        if matches:
            score, _, issue = max(matches)
            if score >= 0.2:
                proposals.append((score, upper, ref, issue))
    # ponytail: bounded lexical shortlist for occurrences the repeat-only upstream dropped.
    return [{'cluster_id': f'one-{ref}', 'category': issue['category'], 'title': issue['title'],
             'summary': f"{issue['scope']}：{issue['cause']}", 'layer': 'none', 'event_refs': [ref],
             'regression_hint': issue['issue_id']}
            for _, _, ref, issue in sorted(proposals, reverse=True)[:3]]


def verify_candidates(args, d, ledger, idx, ranked):
    revision, rules = get_rule_context()
    now = time.time()
    internal = [r for r in ranked if not r['category'].startswith('external')]
    low = [r for r in read_jsonl(os.path.join(d, 'low.jsonl')) if r['category'] in ('pitfall', 'automation')]
    covered_refs = {ref for r in internal + low for ref in r['event_refs']}
    unranked = find_unranked_regressions(ledger, idx, covered_refs, now)
    candidates = [(r, {ref: get_observation(idx[ref], now) for ref in r['event_refs'] if ref in idx})
                  for r in internal + low + unranked]
    since = min((ev['ts'] for _, events in candidates for ev in events.values()), default=now)
    changes = later_changes(since) if candidates else []
    # Cached repository discovery also finds fixes that precede the current rolling window.
    repositories = ({digest(os.path.realpath(repo)): repo for repo in list_repos()}
                    if any(x['status'] == 'fixed' for x in ledger.issues.values()) else {})
    rows, checked, skipped = [], 0, 0
    # Give an observed possible regression a chance even if today's map put it below the two-event threshold.
    ranked_ids = {r['cluster_id'] for r in internal}
    ordered_changes = sorted(changes, key=lambda c: -c['ts'])
    fix_cache = {}
    prepared = []
    for r, events in candidates:
        matches = ledger.find_history(r, events)
        if (issue_id := r.get('regression_hint')) and ledger.issues[issue_id] not in matches:
            matches = [ledger.issues[issue_id], *matches[:7]]
        possible_regression = any(i['status'] == 'fixed' and i.get('fix') and
                                  any(e['ts'] >= i['fix']['effective_ts'] for e in events.values()) for i in matches)
        if r['cluster_id'] in ranked_ids or possible_regression:
            prepared.append((0 if possible_regression else 2 if matches else 1, r, events))
    prepared.sort(key=lambda item: item[0])
    with cf.ThreadPoolExecutor(CONCURRENCY) as executor:
        for start in range(0, len(prepared), CONCURRENCY):
            batch = prepared[start:start + CONCURRENCY]
            batch_rows, used, omitted = verify_batch(ledger, batch, idx, ordered_changes, now, revision, rules,
                                                      repositories, fix_cache, executor,
                                                      args.top - checked, args.budget)
            rows.extend(batch_rows)
            checked += used
            skipped += omitted
    return rows, skipped


def verify_batch(ledger, batch, idx, ordered_changes, now, revision, rules, repositories, fix_cache,
                 executor, limit, budget):
    rows, jobs, skipped = [], [], 0
    for _, r, events in batch:
        history = {i['issue_id']: i for i in ledger.find_history(r, events)}
        if issue_id := r.get('regression_hint'):
            history[issue_id] = ledger.issues[issue_id]
        fixes = {}
        for issue_id, issue in history.items():
            if issue_id not in fix_cache or fix_cache[issue_id][0] != issue.get('fix'):
                fix_cache[issue_id] = (issue.get('fix'), get_current_fix(issue, repositories))
            fixes[issue_id] = fix_cache[issue_id][1]
        latest = max((e['ts'] for e in events.values()), default=now)
        per_item = {c['id']: c for c in ordered_changes[:60] if c['ts'] > latest}
        row = {'key': r['cluster_id'], 'status': 'ok', 'map': r, 'out': None, 'disposition': 'review'}
        if len(events) != len(r['event_refs']):
            row.update(status='failed', errors=['候选证据引用缺失'])
            rows.append(row)
            continue
        payload = {k: r[k] for k in ('category', 'title', 'summary', 'layer')}
        payload['events'] = [dict(expand(idx[ref]), ts=e['ts'], ts_start=e['ts_start'], occurrence=e['occurrence'])
                             for ref, e in events.items()]
        if issue := get_reusable_issue(history, events, now, revision, payload, per_item, fixes):
            state, alert = ledger.display(issue)
            row.update(issue_id=issue['issue_id'], disposition=state, alert=alert)
        elif len(jobs) >= limit or _tokens['n'] >= budget * 0.8:
            skipped += 1
            continue
        else:
            payload.update(current_rules=rules,
                           history=[get_history_payload(i, now, revision, fixes[i['issue_id']]) for i in history.values()],
                           later_changes=[dict(number=i, **{k: c[k] for k in ('when', 'where', 'what')})
                                          for i, c in enumerate(per_item.values(), 1)])

            future = executor.submit(classify_candidate, payload, events, history, per_item)
            jobs.append((row, events, history, fixes, per_item, payload, future))
        rows.append(row)
    for row, events, history, fixes, changes, payload, future in jobs:
        out, model, errors = future.result()
        if out:
            out['item_id'] = row['key']
        row.update(out=out, model=model, errors=errors)
        if not out:
            row['status'] = 'failed'
            continue
        if (issue_id := out['issue_id']) and history[issue_id] is not ledger.issues[issue_id]:
            # Another row changed that issue within this batch. Reconsider against the next snapshot.
            row['issue_id'] = issue_id
            continue
        state, issue, alert = resolve_candidate(ledger, row['map'], out, events, history, fixes, changes,
                                                now, revision, payload)
        row.update(disposition=state, issue_id=issue['issue_id'] if issue else None, alert=alert)
    return rows, len(jobs), skipped


def classify_candidate(payload, events, history, changes):
    def check(out):
        refs_check('independent_refs', set(events))(out)
        number = out['later_change']
        if number is not None and (type(number) is not int or not 1 <= number <= len(changes)):
            raise ValueError('later_change 不是本轮待核实改动的编号')
        if out['identity'] == 'same' and out['issue_id'] not in history:
            raise ValueError('历史问题编号不在输入里')
        if out['identity'] != 'same' and out['issue_id'] is not None:
            raise ValueError('未匹配历史时不能指定问题编号')
        if any(safe_text(v, 1000) is None for v in out.values() if isinstance(v, str)):
            raise ValueError('核实输出疑似含凭据')

    out, model, errors = call_chain(VERIFY_PROMPT, payload, check)
    if out:
        number = out['later_change']
        out = dict(out, covered_by=list(changes)[number - 1] if number is not None else None)
    return out, model, errors


def verify(args):
    d = run_dir(args)
    USAGE.update(path=os.path.join(d, 'usage.jsonl'), stage='verify')
    path = os.path.join(d, 'verified.jsonl')
    meta = {'skipped': 0, 'ledger_error': False}
    ranked, idx = [], {}
    try:
        for name in ('events.jsonl', 'ranked.jsonl', 'low.jsonl'):
            if not os.path.isfile(os.path.join(d, name)):
                raise FileNotFoundError(name)
        idx = event_index(d)
        ranked = read_jsonl(os.path.join(d, 'ranked.jsonl'))
        with open_ledger() as ledger:
            delivery = os.path.join(d, 'delivered.json')
            if os.path.isfile(delivery):
                with open(delivery, encoding='utf-8') as f:
                    ledger.mark_announced(json.load(f).get('health_alerts', []))
            rows, meta['skipped'] = verify_candidates(args, d, ledger, idx, ranked)
            for row in rows:
                if row.get('issue_id') and row['disposition'] != 'review':
                    issue = ledger.issues[row['issue_id']]
                    row['disposition'], row['alert'] = ledger.display(issue)
                    row['map'] = dict(row['map'], verified_title=issue['title'], verified_summary=issue['cause'])
            meta['pending'] = [{k: i[k] for k in ('issue_id', 'title', 'scope', 'cause')}
                               for i in ledger.issues.values() if i['status'] == 'open']
    except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as err:
        print(f'WARN verify: 台账或核实输入不可用 ({type(err).__name__})', file=sys.stderr)
        rows, meta['ledger_error'] = [], True

    external = [r for r in ranked if r['category'].startswith('external')]
    if external and not meta['ledger_error']:
        visible = [{'item_id': row['key'], 'title': row['map']['verified_title']} for row in rows
                   if row['disposition'] in ('new', 'regression', 'worsened', 'open')]

        def one(job):
            r = job['r']
            evs = [expand(idx[ref]) for ref in r['event_refs'] if ref in idx]
            payload = {k: r[k] for k in ('category', 'title', 'summary', 'layer')}
            payload.update(item_id=r['cluster_id'], events=evs, internal_items=visible, later_changes=[])
            out, model, errors = call_chain(EXTERNAL_VERIFY_PROMPT, payload, refs_check('independent_refs', {e['ref'] for e in evs}))
            return {'key': job['key'], 'status': 'ok' if out else 'failed', 'map': r,
                    'out': out, 'model': model, 'errors': errors}

        jobs = [{'key': r['cluster_id'], 'r': r} for r in external]
        extra, _, stopped = swarm(jobs, one, os.path.join(d, 'verified-external.jsonl'), args.budget)
        rows.extend(extra)
        meta['skipped'] += stopped

    failed = sum(r['status'] != 'ok' for r in rows) + int(meta['ledger_error'])
    meta['incomplete'] = bool(failed or meta['skipped'])
    write_jsonl(path, rows)
    meta['verified_digest'] = file_digest(path)
    write_jsonl(os.path.join(d, 'verify-state.jsonl'), [meta])
    receipt('verify', 'partial' if meta['incomplete'] else 'ok',
            {'in': len(rows) + meta['skipped'] + int(meta['ledger_error']), 'out': len(rows) - failed + int(meta['ledger_error']),
             'failed': failed, 'skipped': meta['skipped']}, ['verified.jsonl', 'verify-state.jsonl'], tokens=_tokens['n'],
            failures_path='verified.jsonl' if failed else None)


# ---------- 抽查材料 ----------

def sample(args):
    d = run_dir(args)
    idx = event_index(d)
    rows = [r for r in read_jsonl(os.path.join(d, 'verified.jsonl')) if r['status'] == 'ok'
            and r.get('out') and r['out']['verdict'] == 'confirmed'
            and not r['map']['category'].startswith('external')]
    random.seed(args.seed)
    for r in random.sample(rows, min(args.n, len(rows))):
        print(f"=== {r['key']} {r['map']['title']} | verdict={r['out']['verdict']} layer={r['out']['layer']}")
        for ref in r['out']['independent_refs']:
            e = expand(idx[ref])
            print(f'--- {ref} {e["date"]}\n{e["text"][:900]}')
    receipt('sample', 'ok', {'in': len(rows), 'out': min(args.n, len(rows)), 'failed': 0}, [])


# ---------- 报告 ----------

def usage_section(d, leader_session):
    """按模型汇总 token：蜂群来自 usage.jsonl；leader 来自 state.db 里该会话的计数。"""
    rows = read_jsonl(os.path.join(d, 'usage.jsonl'))
    out = ['| 模型 | 角色 | 调用 | 不合格 | 输入 | 其中缓存 | 输出 | 其中推理 | 合计 |', '|---|---|---|---|---|---|---|---|---|']
    agg = {}
    for r in rows:
        a = agg.setdefault(r['model'], {'calls': 0, 'bad': 0, 'prompt': 0, 'cached': 0, 'completion': 0, 'reasoning': 0, 'total': 0})
        a['calls'] += 1
        a['bad'] += not r['ok']
        for k in ('prompt', 'cached', 'completion', 'reasoning', 'total'):
            a[k] += r[k] or 0
    for m, a in sorted(agg.items(), key=lambda x: -x[1]['total']):
        out.append(f"| {m} | 蜂群 | {a['calls']} | {a['bad']} | {a['prompt']:,} | {a['cached']:,} | {a['completion']:,} | "
                   f"{a['reasoning']:,} | {a['total']:,} |")
    if not rows:
        # ponytail: 旧运行没有 usage.jsonl，只能用回执里的阶段总数，拆不出输入输出
        rc = [json.loads(l) for l in open(os.path.join(d, 'run.log')) if l.startswith('{')] if os.path.exists(os.path.join(d, 'run.log')) else []
        for r in rc:
            if r.get('tokens') and r.get('model_calls'):
                models = '、'.join(f'{k} {v} 次' for k, v in r['model_calls'].items())
                out.append(f"| {models} | 蜂群 {r['stage']} | {sum(r['model_calls'].values())} | — | — | — | — | — | {r['tokens']:,}（回执汇总，未拆分） |")
    total = sum(a['total'] for a in agg.values())
    if leader_session:
        con = sqlite3.connect(f'file:{STATE_DB}?mode=ro', uri=True)
        s = con.execute('select model, input_tokens, cache_read_tokens, output_tokens, reasoning_tokens from sessions where id=?',
                        (leader_session,)).fetchone()
        con.close()
        if s:
            # state.db 的 input_tokens 不含缓存读取（cache_read 单独计），与蜂群口径对齐：输入 = input + cache_read
            inp = (s[1] or 0) + (s[2] or 0)
            lt = inp + (s[3] or 0)
            out.append(f'| {s[0]} | leader | — | — | {inp:,} | {s[2] or 0:,} | {s[3] or 0:,} | {s[4] or 0:,} | {lt:,} |')
            total += lt
    else:
        out.append('| （leader） | leader | — | — | — | — | — | — | 未计入：MVP 由交互会话代行 leader |')
    if rows:
        by_stage = {}
        for r in rows:
            by_stage[r['stage']] = by_stage.get(r['stage'], 0) + (r['total'] or 0)
        out += ['', '按阶段：' + '；'.join(f'{k} {v:,}' for k, v in by_stage.items()) + f'。可计入合计 {total:,} token。']
    return out


def render(args):
    d = run_dir(args)
    idx = event_index(d)
    with open(os.path.join(d, 'meta.json'), encoding='utf-8') as f:
        meta = json.load(f)
    ver = read_jsonl(os.path.join(d, 'verified.jsonl'))
    items = read_jsonl(os.path.join(d, 'items.jsonl'))
    low = read_jsonl(os.path.join(d, 'low.jsonl'))
    verify_state = read_jsonl(os.path.join(d, 'verify-state.jsonl'))
    state = verify_state[0] if verify_state else {'incomplete': True, 'pending': []}
    if not verify_state or not os.path.isfile(os.path.join(d, 'verified.jsonl')) or (
            state.get('verified_digest') != file_digest(os.path.join(d, 'verified.jsonl'))):
        state, ver = {'incomplete': True, 'pending': []}, []
    ok = [r for r in ver if r['status'] == 'ok']
    labels = {'new': '新增', 'regression': '回归', 'worsened': '影响扩大'}
    by_issue = {}
    for row in ok:
        if row.get('disposition') in labels and row.get('issue_id'):
            # Multiple clusters can point at one incident family; one row per issue.
            previous = by_issue.get(row['issue_id'])
            if previous is None or row.get('out'):
                by_issue[row['issue_id']] = row
    conf = sorted(by_issue.values(), key=lambda r: (
        {'regression': 0, 'worsened': 1, 'new': 2}[r['disposition']],
        -len({idx[x]['session'] for x in (r.get('out') or {}).get('independent_refs', []) if x in idx}), r['issue_id']))
    ext = [r for r in ok if r.get('out') and r['out']['verdict'] == 'confirmed'
           and r['map']['category'].startswith('external')]
    weak = [r for r in ok if r.get('disposition') == 'review'
            or (r.get('out') and r['out']['verdict'] == 'insufficient')]
    calls = sum(1 for r in items + ver if r.get('model'))
    fails = sum(r['status'] != 'ok' for r in items + ver) + int(state.get('ledger_error', False))
    counts = {kind: sum(r['disposition'] == kind for r in conf) for kind in labels}
    warning = ' · 核实不完整' if state['incomplete'] else ''
    prompt_versions = ' / '.join(read_prompt_schema(name)['$id'] for name in (MAP_PROMPT, VERIFY_PROMPT, GROUP_PROMPT))
    L = [f"# 健康体检 · {os.path.basename(d)} · 新增 {counts['new']} 条 / 回归 {counts['regression']} 条 / 影响扩大 {counts['worsened']} 条{warning}{{FLAGS}}", '',
         f"> 窗口 {meta['window_start']}–{meta['window_end']}｜会话 {meta['sessions']}｜"
         f"修复类提交 {meta['by_source'].get('git_fix_commits', 0)}｜簇 {len(items)}｜模型调用 {calls}｜失败 {fails}｜"
         f"prompt {prompt_versions}", '', '## 结论', '{CONCLUSION}', '', '## 需要你看的（Top 5）',
         '| # | 类别 | 一句话 | 独立事件数 | 建议层级 | 状态 |', '|---|---|---|---|---|---|']
    for r in conf[:5]:
        o = r.get('out') or {}
        n = len({idx[x]['session'] for x in o.get('independent_refs', []) if x in idx})
        L.append(f"| {r['issue_id']} | {r['map']['category']} | {r['map'].get('verified_title', r['map']['title'])} | {n or '沿用核实'} | {o.get('layer', r['map']['layer'])} | {labels[r['disposition']]} |")
    if not conf:
        L.append('| — | — | 核实不完整 | — | — | — |' if state['incomplete'] else '| — | — | 无 | — | — | — |')
    L += ['', '## 条目']
    for r in conf:
        o, m = r.get('out') or {}, r['map']
        ev = []
        for x in o.get('independent_refs', []):
            e = idx.get(x, {})
            loc = e.get('sha', '')[:10] if e.get('source') == 'git' else e.get('session', '')[:24]
            ev.append(f"`{x}`（{e.get('source')} {loc}，{e.get('date')}）")
        L += [f"### [{r['issue_id']}] {m.get('verified_title', m['title'])}", f"- 现象：{m.get('verified_summary', m['summary'])}",
              f"- 证据：{'、'.join(ev) or '沿用台账已核实证据'}",
              f"- 建议：{o.get('suggestion') or '见前次核实'}",
              f"- 状态：{labels[r['disposition']]}", '']
    if not conf:
        L += ['无已核实的新发现。' if not state['incomplete'] else '本次未完成核实。', '']
    L += ['## 待处理（已证实，未修）']
    for issue in state.get('pending', []):
        L.append(f"- [{issue['issue_id']}] {issue['title']}｜{issue['scope']}｜{issue['cause']}")
    L += ['', '## 本次排除（不进 Top 5）']
    for r in ok:
        exclusion = {'fixed': '已修复', 'false_positive': '误报', 'wont_fix': '明确不修'}.get(r.get('disposition'))
        if exclusion:
            L.append(f"- [{r['issue_id']}] {r['map']['title']}：{exclusion}")
    if state['incomplete']:
        L += ['', f"核实不完整：台账或输入异常 {int(state.get('ledger_error', False))}，未核 {state.get('skipped', 0)} 条。"]
    L += ['', '## 外部新动向（≤7 天）']
    ids = {r['key']: r['issue_id'] for r in ok if r.get('issue_id')}
    for i, r in enumerate(ext, 1):
        e = idx.get(r['out']['independent_refs'][0], {}) if r['out']['independent_refs'] else {}
        att = r['out']['attach_to']
        rel = f"挂到 [{ids.get(att, att)}]" if att else '技术栈相关'
        L += [f"### [E-{i}] {r['map']['title']}", f"- 来源：{e.get('url', '')}，{e.get('date', '')}",
              f"- 和我们的关系：{rel}", f"- 建议：{r['out']['suggestion']}", '']
    if not ext:
        L += ['无', '']
    L += ['## 待复核 / 单次出现 / 证据不足']
    for r in weak:
        reason = (r.get('out') or {}).get('reason') or '未能把当前证据和历史结论对齐'
        L.append(f"- {r['map']['title']}：{reason}")
    handled = {r['key'] for r in ok}
    for r in low:
        if r['cluster_id'] not in handled:
            L.append(f"- {r['title']}（判定为 {r['category']}，独立事件 {r['independent_events']}）")
    if not weak and not any(r['cluster_id'] not in handled for r in low):
        L.append('无')
    L += ['', '## Token 消耗'] + usage_section(d, args.leader_session)
    L += ['', '## 本次运行异常', '{ANOMALIES}', '']
    md = '\n'.join(L)
    alerts = [(r['issue_id'], r['alert']) for r in conf[:5]]
    manifest = {'top_digest': get_top_digest(section(md, '需要你看的（Top 5）'), alerts), 'alerts': alerts}
    write_atomic_text(os.path.join(d, 'report.md'), md + '\n<!-- health-scan-alerts ' + json.dumps(manifest) + ' -->\n')
    receipt('render', 'partial' if state['incomplete'] else 'ok',
            {'in': len(ver), 'out': len(conf) + len(ext), 'failed': int(state['incomplete'])}, ['report.md'],
            note='只渲染文件，未投递；{CONCLUSION}{ANOMALIES}{FLAGS} 由 leader 填')


def section(md, name):
    m = re.search(rf'^## {re.escape(name)}\n(.*?)(?=^## |\Z)', md, re.S | re.M)
    return m.group(1).strip() if m else ''


def write_atomic_text(path, text):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=os.path.dirname(path), delete=False) as f:
        tmp = f.name
        try:
            f.write(text)
            f.flush()
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def get_top_digest(top, alerts):
    return digest([top, alerts])


def get_report_alerts(md):
    match = re.search(r'\n<!-- health-scan-alerts ([^\n]+) -->\s*\Z', md)
    if match is None:
        raise ValueError('报告缺少与 Top 5 绑定的告警清单')
    manifest = json.loads(match[1])
    top = section(md, '需要你看的（Top 5）')
    alerts = manifest['alerts']
    if not top or manifest['top_digest'] != get_top_digest(top, alerts):
        raise ValueError('Top 5 内容和告警清单不匹配')
    ids = re.findall(r'^\| (HS-[0-9a-f]{12}) \|', top, re.M)
    if len(ids) > 5 or len(ids) != len(set(ids)) or ids != [issue_id for issue_id, _ in alerts] or not all(
            re.fullmatch(r'[0-9a-f]{64}', key) for _, key in alerts):
        raise ValueError('Top 5 编号和告警键不匹配')
    return alerts


def record_delivery(mark):
    with open(mark, encoding='utf-8') as f:
        alerts = json.load(f).get('health_alerts', [])
    if alerts:
        with open_ledger() as ledger:
            ledger.mark_announced(alerts)


def decide(args):
    if not all((args.issue_id, args.by, args.reason)):
        raise SystemExit('decide 需要 --issue-id、--by 和 --reason')
    by, reason = safe_text(args.by.strip(), 80), safe_text(args.reason.strip(), 300)
    if not by or not reason:
        raise SystemExit('不修决定的记录含疑似凭据或为空')
    try:
        with open_ledger() as ledger:
            now = time.time()
            if args.fixed_at:
                instant = dt.datetime.fromisoformat(args.fixed_at)
                ref = safe_text((args.evidence or '').strip(), 300)
                if instant.tzinfo is None or not ref or not 0 < instant.timestamp() <= now:
                    raise ValueError('修复需要带时区的生效时间和证据引用')
                ledger.record_fix(args.issue_id, by, reason, ref, instant.timestamp(), now)
            elif args.evidence:
                raise ValueError('--evidence 只用于已生效修复')
            else:
                ledger.decide(args.issue_id, by, reason, now)
    except (OSError, ValueError, sqlite3.DatabaseError) as err:
        raise SystemExit(f'不修决定未记录 ({type(err).__name__})') from err
    receipt('decide', 'ok', {'in': 1, 'out': 1, 'failed': 0}, [])


def deliver(args):
    """⑥ 投递简版：标题行 + 结论 + Top 5 + token 合计 + 全文路径。"""
    d = run_dir(args)
    path = os.path.join(d, 'report.md')
    mark = os.path.join(d, 'delivered.json')
    if os.path.exists(mark) and not args.force:
        record_delivery(mark)
        receipt('deliver', 'ok', {'in': 1, 'out': 0, 'failed': 0, 'skipped': 1}, ['delivered.json'],
                note='同一运行目录已投递过，跳过；要重投加 --force')
        return
    with open(path, encoding='utf-8') as f:
        md = f.read()
    if re.search(r'\{(FLAGS|CONCLUSION|ANOMALIES)\}', md):
        raise SystemExit('报告还有未填的占位符，leader 先填完再投递')
    try:
        alerts = get_report_alerts(md)
    except (ValueError, KeyError, TypeError) as err:
        raise SystemExit('报告的 Top 5 无法与告警清单核对，未投递') from err
    title = md.splitlines()[0].lstrip('# ').strip()
    tok = section(md, 'Token 消耗')  # 按模型的表 + 按阶段一行，原样带上
    body = '\n\n'.join(x for x in [
        '**结论**\n' + section(md, '结论'),
        '**需要你看的（Top 5）**\n' + section(md, '需要你看的（Top 5）'),
        '**Token 消耗（按模型）**\n' + tok if tok else '',
        f'全文：`{path}`'] if x)
    if safe_text(body, 60000) is None:
        raise SystemExit('简版里疑似有凭据，停止投递')
    level = 'warn' if re.search(r'截断|核实不完整|结果不完整|未完成|回归 [1-9]', title) else 'info'
    push = os.environ.get('BBT_HEALTH_SCAN_DELIVERY_SCRIPT')
    if not push:
        raise SystemExit('未配置 BBT_HEALTH_SCAN_DELIVERY_SCRIPT，不投递')
    p = subprocess.run([sys.executable, push, '--title', title, '--source', 'health-scan', '--level', level],
                       input=body.encode(), capture_output=True, timeout=60)
    status = 'ok' if p.returncode == 0 else 'failed'
    if status == 'failed':
        print(p.stderr.decode()[:300], file=sys.stderr)
    else:
        write_atomic_text(mark, json.dumps({'at': dt.datetime.now().isoformat(timespec='seconds'),
                                           'title': title, 'level': level, 'health_alerts': alerts}, ensure_ascii=False))
        record_delivery(mark)
    receipt('deliver', status, {'in': 1, 'out': int(status == 'ok'), 'failed': int(status != 'ok')}, ['report.md'],
            note=f'level={level}，正文 {len(body)} 字')
    if status == 'failed':
        sys.exit(1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['collect', 'cluster', 'map', 'rank', 'verify', 'sample', 'render', 'deliver', 'decide'])
    ap.add_argument('--issue-id', help='decide：报告里的 HS 编号')
    ap.add_argument('--by', help='decide：决定人')
    ap.add_argument('--reason', help='decide：决定的依据，范围沿用该问题记录')
    ap.add_argument('--fixed-at', help='decide：记录已生效修复的 ISO 8601 时间（含时区），默认记录不修')
    ap.add_argument('--evidence', help='decide：已生效修复的证据引用，和 --fixed-at 一起提供')
    ap.add_argument('--run-dir')
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--top', type=int, default=None)
    ap.add_argument('--threshold', type=float, default=0.3)
    ap.add_argument('--budget', type=int, default=1_500_000, help='本步模型调用 total_tokens 上限')
    ap.add_argument('--n', type=int, default=3)
    ap.add_argument('--seed', type=int, default=None)
    ap.add_argument('--force', action='store_true', help='deliver：同一目录已投递过也重投')
    ap.add_argument('--leader-session', help='cron 运行时传 leader 会话 id，按 state.db 计入它的 token')
    args = ap.parse_args()
    if args.top is None:
        args.top = 60 if args.cmd == 'cluster' else 10
    {'collect': collect, 'cluster': cluster, 'map': map_, 'rank': rank, 'verify': verify,
     'sample': sample, 'render': render, 'deliver': deliver, 'decide': decide}[args.cmd](args)


if __name__ == '__main__':
    main()
