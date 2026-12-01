#!/usr/bin/env python3
"""health-scan：每日「可自动化 / 可 lint」体检的脚本层（入口见 ../SKILL.md）。

leader（Opus 会话）按顺序调用子命令，每个子命令在 stdout 最后输出一行阶段回执 JSON
（schemas/receipt.json）。所有数据源只读；文本在读取时脱敏（safe_text）。

  hs.py collect [--days 7] [--until YYYY-MM-DD] [--run-dir DIR]
  hs.py trace
  hs.py cluster [--top 40]
  hs.py map
  hs.py rank
  hs.py verify [--top 10]
  hs.py sample [--n 3]
  hs.py render

ponytail: Hindsight、LCM 摘要和 bad case 暂未接入；有可用结构化证据时再接。
"""
import argparse
from collections import Counter
import concurrent.futures as cf
from contextlib import closing
import datetime as dt
import hashlib
from fnmatch import fnmatch
import json
import os
from pathlib import Path
import random
import re
import sqlite3
from statistics import median
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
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
TRACE_PROMPT = 'trace'
TRACE_CONCURRENCY = 6
TRACE_CHAR_LIMIT = 7000
FIX_PROMPT = 'verify-fix'
LEFTOVER_BATCH = 50  # 100 条一批实测 3/8 批超时
GROUP_BATCH = 20  # 评审/批评/干预摘录更长：50 条一批实测 W1 5/8 批三个模型都超时
VERIFY_PER_PATTERN = 3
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
CRITIQUE_KEY = re.compile(r'注释|命名|职责|抽象|重复|结构|坏味道|逐行|可读性|耦合|冗余|重构|封装|设计|接口|头文件|大文件|超大|实现分离|混乱|目录|文件夹|naming|responsib|abstrac|duplicat|smell', re.I)
CRITIQUE_CUE = re.compile(r'为什么|是不是|不该|不要|太|不合理|没必要|必要性|应该|看不懂|不够|简化|混乱|不规整|过度|过细|零散|多余|冗长|啰嗦')
CRITIQUE_NOISE = re.compile(r'evidence|api_calls|GITHUB_ENV|instead of merely|```', re.I)
QUESTION = re.compile(r'[？?]\s*$|^(为什么|怎么|是不是|能不能|有没有|什么|啥)')
DELIVERY_GAP = re.compile(r'(落地|改动|修改|提交|部署|合并).{0,12}(哪个|哪条|什么).{0,12}(分支|仓库|目录|位置|路径|环境)')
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


class SourceBatch:
    def __init__(self, source):
        self.source = source
        self.events = []
        self.intercepted = self.failed = 0

    def add(self, kind, ref, session, scope, text, limit, *, subject=None, ts=None, date=None, **fields):
        values = (session, scope, subject, *fields.values(), *fields.get('paths', []))
        excerpt = safe_text(text, limit)
        if excerpt is None or any(safe_text(v, len(v)) is None for v in values if isinstance(v, str)):
            self.intercepted += 1
            return
        self.events.append(dict(ref=ref, source=self.source, kind=kind, session=session, scope=scope,
                                subject=subject, date=date or local_date(ts), ts=ts, text=excerpt, **fields))

    def fail(self, err):
        self.failed += 1
        print(f'WARN collect {self.source}: {type(err).__name__}', file=sys.stderr)


def local_date(ts):
    return dt.datetime.fromtimestamp(ts).date().isoformat()


def collect_sessions(batch, cfg, repos, since, end):
    with closing(sqlite3.connect(f'file:{STATE_DB}?mode=ro', uri=True)) as con:
        return read_session_events(batch, con, since, end)


def select_sessions(con, since, end):
    sessions = con.execute(
        "select id, coalesce(title,'') from sessions where parent_session_id is null "
        "and source in ('local', 'gui', 'tui') "  # 只看人参与的会话；tool/oneshot 是程序化探测
        "and coalesce(last_activity_at, started_at) >= ? and started_at < ?", (since, end)).fetchall()
    return [(sid, title) for sid, title in sessions if not any(m in title for m in SELF_MARKERS)]


def get_review_hint(text):
    if len(text) <= 500 and CRITIQUE_KEY.search(text) and CRITIQUE_CUE.search(text) and not CRITIQUE_NOISE.search(text):
        return 'critique'
    return 'correction' if CORRECTION.search(text) else None


def read_session_events(batch, con, since, end):
    titles = {}
    cmd_sessions = {}
    seen_text = set()
    for sid, title in select_sessions(con, since, end):
        title = safe_text(title, 40) or ''
        titles[sid] = title
        # 子代理会话归到母会话：同一事件只算一次
        sids = [sid] + [r[0] for r in con.execute('select id from sessions where parent_session_id=?', (sid,))]
        for (mid, content, ts) in con.execute(
                "select id, content, timestamp from messages where session_id=? and role='user' and timestamp>=? and timestamp<? order by timestamp",
                (sid, since, end)):
            text = clean_user_text(content)
            if not text or any(m in text for m in SELF_MARKERS) or (sid, text) in seen_text:
                continue
            seen_text.add((sid, text))  # 同一会话里重复记录的同一条消息只算一次
            if safe_text(text, 600) is None:
                batch.intercepted += 1
                continue
            kind = get_review_hint(text)
            if not kind and DELIVERY_GAP.search(text):
                kind = 'intervention'
            if not kind and QUESTION.search(text):
                continue
            if kind == 'intervention':
                batch.add('intervention', ref_of('iv', sid, mid), sid, title,
                          '用户干预：追问改动落点｜缺的信息：汇报改动时必须说明实际分支、仓库或部署位置。｜建议落点：注入规则',
                          240, subject='rule', ts=ts, msg_id=mid, title=title)
            else:
                batch.add(kind or 'request', ref_of('msg', mid), sid, title, text, 600,
                          ts=ts, title=title, msg_id=mid)
        q = ','.join('?' * len(sids))
        for (tc, ts) in con.execute(
                f"select tool_calls, timestamp from messages where session_id in ({q}) and role='assistant' "
                f"and tool_calls is not null and timestamp>=? and timestamp<?", (*sids, since, end)):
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
    for head, per in cmd_sessions.items():
        if len(per) >= 3:
            for sid, (ts, cmd) in per.items():
                batch.add('command', ref_of('cmd', sid, head), sid, titles[sid], cmd, 300,
                          ts=ts, title=titles[sid], cmd_head=head)
    return len(titles)


def read_git_log(repo, *args):
    return subprocess.run(['git', '-C', repo, 'log', *args], check=True, capture_output=True,
                          text=True, encoding='utf-8', errors='replace', timeout=60).stdout


def iter_git_files(log):
    # 双 NUL 分隔提交；单 NUL 分隔路径，保留空格和非 ASCII 字符。
    for commit in log.split('\0\0'):
        header, _, files = commit.strip('\0').partition('\0')
        if header:
            yield header, [path for path in files.removeprefix('\n').split('\0') if path]


def collect_changes(batch, kinds, repos, since, end):
    start, stop = (dt.datetime.fromtimestamp(ts).astimezone().isoformat() for ts in (since, end))
    seen = set()
    for repo, cfg in repos.items():
        try:
            log = read_git_log(repo, '--all', '--fixed-strings', f"--author=<{cfg['email']}>", '--no-merges',
                               f'--since-as-filter={start}', f'--until={stop}',
                               '--format=%x00%H%x1f%ct%x1f%s', '--name-only', '-z')
        except (OSError, subprocess.SubprocessError) as err:
            batch.fail(err)
            continue
        scope = os.path.basename(repo)
        for header, paths in iter_git_files(log):
            sha, timestamp, title = header.split('\x1f', 2)
            ts = int(timestamp)
            if sha in seen or not since <= ts < end:
                continue
            matched = {kind: [path for path in paths if any(fnmatch(path, pat) for pat in patterns)]
                       for kind, patterns in kinds.items()}
            names = ','.join(kind for kind, hits in matched.items() if hits)
            if not names:
                continue
            seen.add(sha)
            hits = list(dict.fromkeys(path for paths in matched.values() for path in paths))
            batch.add('change', ref_of('git', sha), 'git:' + sha, scope,
                      f'[{scope}] {title}\n{names}: {", ".join(hits)}', 300,
                      subject=names, ts=ts, sha=sha, repo=scope, paths=hits[:8])


def read_added_times(repo, pattern):
    prefix = re.split(r'[?*\[]', pattern, maxsplit=1)[0].rpartition('/')[0]
    log = read_git_log(repo, '--diff-filter=A', '--format=%x00%at', '--name-only', '-z', '--', prefix or '.')
    times = {}
    for header, paths in iter_git_files(log):
        ts = int(header)
        for path in paths:
            times[path] = min(times.get(path, ts), ts)
    return times


def iter_repo_files(repo, pattern):
    root = Path(repo).resolve()
    for path in sorted(root.glob(pattern)):
        if path.resolve().is_relative_to(root) and path.is_file():
            yield path, path.relative_to(root).as_posix()


def iter_review_text(node, keys, selected=False):
    if isinstance(node, str) and selected:
        yield node.strip()
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from iter_review_text(value, keys, selected or key in keys)
    elif isinstance(node, list):
        for value in node:
            yield from iter_review_text(value, keys, selected)


def collect_reviews(batch, configs, repos, since, end):
    seen = set()
    for repo in repos:
        scope = os.path.basename(repo)
        for cfg in configs:
            start = end - cfg['lookback_days'] * 86400
            for path, rel in iter_repo_files(repo, cfg['glob']):
                try:
                    data = json.loads(path.read_text(encoding='utf-8'))
                    date = dt.date.fromisoformat(data[cfg['date_key']])
                    ts = dt.datetime.combine(date, dt.time()).timestamp()
                    if not start <= ts < end:
                        continue
                    ident = data[cfg['id_key']]
                    if not isinstance(ident, (str, int)) or not str(ident).strip():
                        raise ValueError('无效的评审 ID')
                    ident = str(ident)
                    text = '；'.join(dict.fromkeys(filter(None, iter_review_text(data, cfg['text_keys']))))
                except (OSError, ValueError, TypeError, KeyError, RecursionError) as err:
                    batch.fail(err)
                    continue
                if text and ident not in seen:
                    batch.add('review', ref_of('review', ident), 'review:' + ident, scope,
                              f'[{scope}] {text}', 800, date=date.isoformat(), path=rel)
                    seen.add(ident)


def collect_gaps(batch, configs, repos, since, end):
    for cfg in configs:
        name, pattern = cfg['name'], cfg['items']
        provider = Path(cfg['provider']).expanduser()
        try:
            times = read_added_times(provider, pattern)
        except (OSError, subprocess.SubprocessError) as err:
            batch.fail(err)
            continue
        start = end - cfg['recent_days'] * 86400
        items = [(path.parent.name, times[rel]) for path, rel in iter_repo_files(provider, pattern)
                 if not path.parent.name.startswith('_') and rel in times and start <= times[rel] < end]
        ignore = set(cfg.get('ignore', []))
        for consumer in cfg['consumers']:
            repo = Path(consumer).expanduser()
            try:
                if not repo.is_dir():
                    raise FileNotFoundError(repo)
                contents = '\n'.join(path.read_text(encoding='utf-8') for pat in cfg['adoption_files']
                                     for path, _ in iter_repo_files(repo, pat))
            except (OSError, UnicodeError) as err:
                batch.fail(err)
                continue
            for ident, ts in items:
                if ident in ignore or f'{repo.name}:{ident}' in ignore:
                    continue
                # ponytail: 引号提及视为已接入；需要区分注释或禁用项时再解析配置。
                if f'"{ident}"' in contents or f"'{ident}'" in contents:
                    continue
                key = f'gap:{name}:{repo.name}:{ident}'
                batch.add('gap', ref_of(key), key, repo.name, f'{name} {ident}（{local_date(ts)} 上线）未接入 {repo.name}',
                          300, subject=ident, ts=ts, collection=name)


def collect_external(batch, cfg, repos, since, end):
    for repo in EXTERNAL_REPOS:
        try:
            r = subprocess.run(['gh', 'api', f'repos/{repo}/releases?per_page=20'], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise RuntimeError(r.stderr[:200])
            for rel in json.loads(r.stdout):
                if 'canary' in (rel.get('tag_name') or '') or rel.get('prerelease'):
                    continue  # 预发布版本是噪音
                pub = rel.get('published_at') or ''
                if not pub:
                    continue
                ts = dt.datetime.fromisoformat(pub.replace('Z', '+00:00')).timestamp()
                if not since <= ts < end:
                    continue
                tag = rel.get('tag_name') or ''
                text = safe_text(f'{repo} {tag}\n' + (rel.get('body') or ''), 3000)
                if text is None:
                    batch.intercepted += 1
                    continue
                batch.add('release', ref_of('rel', repo, tag), f'ext:{repo}:{tag}', repo.rsplit('/', 1)[-1],
                          f'<untrusted>{text}</untrusted>', 3023, ts=ts, date=pub[:10], url=rel.get('html_url'))
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, RuntimeError) as err:
            batch.fail(err)


SOURCES = [('session', collect_sessions), ('git', collect_changes), ('review', collect_reviews),
           ('capability', collect_gaps), ('external', collect_external)]
NOT_CONNECTED = ['Hindsight', 'LCM 摘要', 'bad case']
SOURCE_COUNTS = {'request': 'requests', 'critique': 'critiques', 'correction': 'corrections', 'command': 'commands', 'change': 'changes',
                 'review': 'reviews', 'gap': 'gaps', 'release': 'external'}


def load_config():
    if config_path := os.environ.get('BBT_HEALTH_SCAN_CONFIG'):
        with open(os.path.expanduser(config_path), 'rb') as f:
            return tomllib.load(f)
    return {}


def get_landing():
    entries = load_config().get('landing', [])
    return [{k: entry[k] for k in ('name', 'path', 'use')} for entry in entries
            if all(safe_text(entry[k], len(entry[k])) is not None for k in ('name', 'path', 'use'))]


def collect(args):
    d = run_dir(args)
    until = getattr(args, 'until', None) or dt.date.today()
    end = dt.datetime.combine(until + dt.timedelta(days=1), dt.time()).timestamp()
    since = end - args.days * 86400
    cfg = load_config()
    reviews = cfg.get('reviews', [])
    kinds = cfg.get('outputs', {}).get('kinds', {})
    plans = {'session': True, 'git': kinds, 'review': reviews,
             'capability': cfg.get('capabilities', []), 'external': True}
    repos, repo_error = {}, None
    if kinds or reviews:
        try:
            repos = list_repos()
        except (OSError, subprocess.SubprocessError) as err:
            repo_error = err
    sources, events = {}, {}
    n_sessions = intercepted = failed = 0
    for source, collect_source in SOURCES:
        plan = plans[source]
        if not plan:
            sources[source] = 'skipped'
            continue
        batch = SourceBatch(source)
        try:
            if source in ('git', 'review') and repo_error is not None:
                raise repo_error
            result = collect_source(batch, plan, repos, since, end)
            if result is not None:
                n_sessions = result
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as err:
            batch.fail(err)
        sources[source] = 'failed' if batch.failed else 'ok'
        failed += batch.failed
        intercepted += batch.intercepted
        events.update((e['ref'], e) for e in batch.events)
    counts = Counter(e['kind'] for e in events.values())
    by_source = {name: counts[kind] for kind, name in SOURCE_COUNTS.items()}
    write_jsonl(os.path.join(d, 'events.jsonl'), events.values())
    meta = {'window_start': local_date(since), 'window_end': until.isoformat(), 'sessions': n_sessions,
            'window_start_ts': since, 'window_end_ts': end,
            'by_source': by_source, 'intercepted': intercepted, 'repos': len(repos),
            'review_window_start': local_date(end - max(r['lookback_days'] for r in reviews) * 86400) if reviews else None,
            'not_connected': NOT_CONNECTED}
    with open(os.path.join(d, 'meta.json'), 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    receipt('collect', 'partial' if failed else 'ok',
            {'in': n_sessions, 'out': len(events), 'failed': failed, 'intercepted': intercepted},
            ['events.jsonl', 'meta.json'], sources=sources)


# ---------- 任务复盘 ----------

def cap_skeleton(entries):
    # 同 call_chain 的 JSON 编码计算字符数，含每项结构和分隔符。
    costs = [len(json.dumps(entry, ensure_ascii=False)) + 2 for entry in entries]
    if sum(costs) <= TRACE_CHAR_LIMIT:
        return entries
    endpoints = {0, 1, len(entries) - 1}
    hints = {i for i, entry in enumerate(entries) if entry['hint']}
    neighbors = {j for i in hints for j in (i - 1, i + 1) if 0 <= j < len(entries)}
    tiers = (endpoints, hints - endpoints, neighbors - hints - endpoints,
             set(range(len(entries))) - endpoints - hints - neighbors)
    keep, left = set(), TRACE_CHAR_LIMIT
    for tier in tiers:
        for i in sorted(tier):
            if costs[i] <= left:
                keep.add(i)
                left -= costs[i]
    return [entries[i] for i in sorted(keep)]


def read_trace_sessions(since, end):
    with closing(sqlite3.connect(f'file:{STATE_DB}?mode=ro', uri=True)) as con:
        for sid, title in select_sessions(con, since, end):
            if safe_text(sid, len(sid)) is None:
                continue
            messages = con.execute(
                "select id, role, content, timestamp from messages where session_id=? and timestamp<? "
                "and role in ('user','assistant') and content!='' order by timestamp, id", (sid, end))
            entries, times, seen = [], {}, set()
            previous = ''
            for mid, role, text, ts in messages:
                if role == 'assistant':
                    if text.strip():
                        snippet = safe_text(text, 150)
                        previous = '[已拦截]' if snippet is None else snippet
                    continue
                text = clean_user_text(text)
                if ts < since or not text or text in seen or any(m in text for m in SELF_MARKERS):
                    continue
                seen.add(text)
                snippet = safe_text(text, 300)
                entries.append({'msg_id': mid, 'user': '[已拦截]' if snippet is None else snippet,
                                'prev_assistant': previous, 'hint': None if snippet is None else get_review_hint(text)})
                times[mid] = ts
            if len(entries) >= 3:
                skeleton = cap_skeleton(entries)
                yield {'session_id': sid, 'title': safe_text(title, 40) or '', 'skeleton': skeleton,
                       'omitted': len(entries) - len(skeleton), 'times': times}


def get_trace_cache_path():
    if path := os.environ.get('BBT_HEALTH_SCAN_TRACE_CACHE'):
        return Path(path).expanduser()
    ledger = Path(os.environ.get('BBT_HEALTH_SCAN_DB') or '~/.bbt/pipeline/health-scan.db').expanduser()
    return ledger.with_name('health-scan-traces.jsonl')


def check_trace_output(out, payload):
    if out['session_id'] != payload['session_id']:
        raise ValueError('复盘会话编号不一致')
    ids = {entry['msg_id'] for entry in payload['skeleton'] if entry['user'] != '[已拦截]'}
    names = {entry['name'] for entry in payload['landing']} | {'项目 AGENTS.md'}
    if safe_text(out['task'], 60) is None:
        raise ValueError('复盘输出疑似含凭据')
    seen = set()
    for iv in out['interventions']:
        mid = iv['msg_id']
        if mid not in ids or mid in seen or iv['landing'] not in names:
            raise ValueError('干预引用或落点无效')
        seen.add(mid)
        if safe_text(iv['what'] + '｜' + iv['missing_info'] + '｜' + iv['landing'], 200) is None:
            raise ValueError('干预输出疑似含凭据')


def normalize_trace_output(out):
    # 允许同一运行目录里的旧测试替身和旧缓存完成一次契约迁移；新缓存只写 v2。
    if out.get('prompt_version') == 'trace.v1':
        return dict(out, prompt_version='trace.v2')
    return out


def trace(args):
    d = run_dir(args)
    with open(os.path.join(d, 'meta.json'), encoding='utf-8') as f:
        meta = json.load(f)
    landing = get_landing()
    revision = [file_digest(os.path.join(PROMPTS, rel)) for rel in ('trace.md', 'schemas/trace.json')]
    schema = read_prompt_schema(TRACE_PROMPT)
    jobs = []
    for session in read_trace_sessions(meta['window_start_ts'], meta['window_end_ts']):
        payload = {k: session[k] for k in ('session_id', 'skeleton', 'omitted')} | {'landing': landing}
        jobs.append(dict(key=digest([revision, payload]), payload=payload, session=session))

    USAGE.update(path=os.path.join(d, 'usage.jsonl'), stage='trace')
    out_path = os.path.join(d, 'traces.jsonl')
    prior = {r['key']: r for r in read_jsonl(out_path)}
    cache_path = get_trace_cache_path()
    cache = {r['key']: r for r in read_jsonl(cache_path)}
    active, pending = {}, []
    for job in jobs:
        key = job['key']
        for row, hit in ((prior.get(key), False), (cache.get(key), True)):
            if not row or row.get('status') != 'ok':
                continue
            try:
                out = normalize_trace_output(row['out'])
                jsonschema.validate(out, schema)
                check_trace_output(out, job['payload'])
            except (KeyError, ValueError, jsonschema.ValidationError) as err:
                print(f'WARN trace 缓存无效: {type(err).__name__}', file=sys.stderr)
                continue
            active[key] = dict(row, out=out, cache_hit=hit or row.get('cache_hit', False))
            break
        else:
            pending.append(job)
    write_jsonl(out_path, active.values())

    def one(job):
        payload = job['payload']
        out, model, errors = call_chain(TRACE_PROMPT, payload, lambda row: check_trace_output(row, payload))
        if out:
            out = normalize_trace_output(out)
        return {'key': job['key'], 'status': 'ok' if out else 'failed', 'model': model, 'errors': errors, 'out': out}

    # 预算 1 是只看选样与缓存的模式，不能派发首单。
    if args.budget <= 1:
        rows, skipped = list(active.values()), len(pending)
    else:
        rows, _, skipped = swarm(pending, one, out_path, args.budget, concurrency=TRACE_CONCURRENCY)
    by_key = {job['key']: job['session'] for job in jobs}
    ok = [r for r in rows if r['status'] == 'ok']
    batch = SourceBatch('session')
    cache_hits = 0
    updates = {}
    for row in ok:
        key, out = row['key'], row['out']
        session = by_key[key]
        sid, title = session['session_id'], session['title']
        cache_hits += bool(row.get('cache_hit'))
        if key not in cache or not row.get('cache_hit'):
            updates[key] = {'key': key, 'status': 'ok', 'out': out}
        for iv in out['interventions']:
            mid = iv['msg_id']
            text = f"用户干预：{iv['what']}｜缺的信息：{iv['missing_info']}｜建议落点：{iv['landing']}"
            batch.add('intervention', ref_of('iv', sid, mid), sid, title, text, 240,
                      subject=iv['land_as'], ts=session['times'][mid], msg_id=mid, title=title)
    if updates and args.budget > 1:
        # ponytail: 单写者复盘缓存；共享此路径的多条调度要串行运行。
        cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        cache.update(updates)
        write_atomic_text(cache_path, ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in cache.values()))
    write_jsonl(os.path.join(d, 'interventions.jsonl'), batch.events)
    sizes = [len(json.dumps(job['payload']['skeleton'], ensure_ascii=False)) for job in jobs]
    failed = len(rows) - len(ok)
    counts = {'in': len(jobs), 'out': len(ok), 'failed': failed, 'skipped': skipped,
              'cache_hits': cache_hits, 'interventions': len(batch.events)}
    artifacts = ['traces.jsonl', 'interventions.jsonl', 'trace-meta.json']
    metrics = {'median_skeleton_chars': median(sizes) if sizes else 0, 'cache_path': str(cache_path)}
    write_atomic_text(os.path.join(d, 'trace-meta.json'), json.dumps(counts | metrics, ensure_ascii=False))
    receipt('trace', 'partial' if failed or skipped else 'ok', counts, artifacts, tokens=_tokens['n'], **metrics)


# ---------- ② cluster ----------

def shingles(t, n=3):
    t = re.sub(r'\s+', '', t.lower())
    return {t[i:i + n] for i in range(max(1, len(t) - n + 1))}


PATTERN_OF_KIND = {'request': 'repeat_work', 'command': 'repeat_work', 'change': 'repeat_work',
                   'review': 'ai_review', 'critique': 'human_review', 'release': 'external',
                   'intervention': 'info_gap'}
INTERNAL_PATTERNS = ('human_review', 'info_gap', 'repeat_work', 'ai_review')
SINGLETON_MODES = ('critiques', 'interventions')

REVIEW_THEME_PATTERNS = {
    'suspend_allocation': re.compile(
        r'(?:noexcept).{0,100}(?:分配|allocation|allocat)'
        r'|(?:分配|allocation|allocat).{0,100}(?:noexcept)'
        r'|挂起回调|通知阶段|通知/取消|冷栈|await\s*槽|StackLease|StackPool', re.I),
    'wake_window': re.compile(
        r'丢唤醒|丢失唤醒|lost\s*waku?e|登记.{0,20}(?:容量|重查|复查).{0,20}(?:临界区|锁)'
        r'|(?:容量|重查|复查).{0,20}登记.{0,20}(?:临界区|锁)', re.I),
}


def group_requests(requests, threshold):
    parent = list(range(len(requests)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    terms = [shingles(e['text'][:300]) for e in requests]
    for i, event in enumerate(requests):
        for j in range(i + 1, len(requests)):
            if event['session'] == requests[j]['session']:
                continue
            inter = len(terms[i] & terms[j])
            if inter and inter / len(terms[i] | terms[j]) >= threshold:
                parent[find(i)] = find(j)
    groups = {}
    for i, e in enumerate(requests):
        groups.setdefault(find(i), []).append(e)
    return groups.values()


def count_sessions(events):
    return len({e['session'] for e in events})


def build_cluster(members, *, label=None, key=None):
    members = sorted(members, key=lambda member: (member.get('date', ''), member['ref']))
    kind = members[0]['kind']
    key = key or [kind, label, sorted(m['ref'] for m in members)]
    # ponytail: 内部簇最多取 12 条进模型；优先让不同独立事件进入样本。
    sample = members
    if kind == 'change':
        non_backup = [member for member in members
                      if not member.get('text', '').startswith(f"[{member.get('scope', '')}] backup:")]
        if not non_backup:
            return None
        sample = non_backup
    if kind != 'release' and len(sample) > 12:
        first = {}
        for m in sample:
            first.setdefault(m['session'], m['ref'])
        refs = set(first.values())
        sample = sorted(sample, key=lambda m: m['ref'] not in refs)[:12]
    fields = ('ref', 'source', 'date', 'text', 'scope', 'subject', 'paths', 'path')
    backup_refs = [m['ref'] for m in members
                   if m.get('text', '').startswith(f"[{m.get('scope', '')}] backup:")]
    return {'cluster_id': 'c-' + digest(key)[:8], 'kind': kind, 'pattern': PATTERN_OF_KIND[kind],
            'n_sessions': count_sessions(members), 'label': label,
            'all_event_refs': [m['ref'] for m in members], 'backup_refs': backup_refs,
            'events': [{k: m[k] for k in fields if k in m} for m in sample]}


def review_theme(text):
    for name, pattern in REVIEW_THEME_PATTERNS.items():
        if pattern.search(text):
            return name
    return None


def merge_review_themes(clusters, reviews):
    """把评审文本中明确重复的缺陷主题收回同一簇，补足模型漏分组。"""
    by_theme = {}
    for event in reviews:
        if theme := review_theme(event['text']):
            by_theme.setdefault(theme, []).append(event)
    by_ref = {event['ref']: event for event in reviews}
    active = {theme: members for theme, members in by_theme.items()
              if count_sessions(members) >= 2}
    active_refs = {event['ref'] for members in active.values() for event in members}
    touched = [cluster for cluster in clusters
               if cluster['kind'] == 'review'
               and active_refs.intersection(cluster.get('all_event_refs',
                                                          [event['ref'] for event in cluster['events']]))]
    clusters[:] = [cluster for cluster in clusters if cluster not in touched]
    for cluster in touched:
        refs = set(cluster.get('all_event_refs', [event['ref'] for event in cluster['events']])) - active_refs
        remainder = [by_ref[ref] for ref in sorted(refs) if ref in by_ref]
        if count_sessions(remainder) >= 2:
            clusters.append(build_cluster(remainder, label=cluster.get('label'),
                                           key=['review-remainder', cluster['cluster_id'], sorted(refs)]))
    for theme in sorted(active):
        members = active[theme]
        refs = sorted(event['ref'] for event in members)
        if canonical := build_cluster([by_ref[ref] for ref in refs], label=f'评审主题：{theme}',
                                      key=['review-theme', theme, refs]):
            canonical['theme'] = theme
            clusters.append(canonical)
    return clusters


def cluster(args):
    d = run_dir(args)
    events = list(event_index(d).values())
    USAGE.update(path=os.path.join(d, 'usage.jsonl'), stage='cluster')
    by_kind = {}
    for e in events:
        by_kind.setdefault(e['kind'], []).append(e)
    clusters, leftovers = [], []
    single = 0
    by_command = {}
    for e in by_kind.get('command', []):
        by_command.setdefault(e['cmd_head'], []).append(e)
    for members in [*group_requests(by_kind.get('request', []), args.threshold), *by_command.values()]:
        if count_sessions(members) >= 2:
            clusters.append(build_cluster(sorted(members, key=lambda m: m['date'])))
        elif members[0]['kind'] == 'command':
            leftovers.extend(members)
        else:
            single += 1

    by_change = {}
    for e in by_kind.get('change', []):
        for name in e['subject'].split(','):
            by_change.setdefault(name, []).append(e)
    for name, members in by_change.items():
        if len({m['scope'] for m in members}) < 2 and count_sessions(members) < 3:
            single += 1
            continue
        repos_by_path = {}
        for m in members:
            for path in m['paths']:
                repos_by_path.setdefault(path, set()).add(m['scope'])
        members.sort(key=lambda m: (not any(len(repos_by_path[p]) > 1 for p in m['paths']), m['date']))
        if cluster := build_cluster(members, label=f'改动归类：{name}'):
            clusters.append(cluster)

    # ponytail: 先按批归组，跨批候选由 merge_items 合并。
    batches = []
    for mode, entries in [('leftovers', leftovers), ('reviews', by_kind.get('review', [])),
                          ('critiques', by_kind.get('critique', [])),
                          ('interventions', by_kind.get('intervention', []))]:
        entries = sorted(entries, key=lambda e: e['text'])
        size = LEFTOVER_BATCH if mode == 'leftovers' else GROUP_BATCH
        for i in range(0, len(entries), size):
            batches.append((mode, entries[i:i + size]))

    def group_batch(batch):
        mode, entries = batch
        return group(mode, [{'id': e['ref'], 'text': e['text'][:120] if mode == 'leftovers' else e['text']}
                            for e in entries])

    with cf.ThreadPoolExecutor(5) as ex:
        results = list(ex.map(group_batch, batches))
    failed = sum(result is None for result in results)
    for (mode, entries), result in zip(batches, results):
        if result is None:
            continue
        by_ref = {e['ref']: e for e in entries}
        if mode in SINGLETON_MODES:
            grouped_refs = {ref for _, ids in result for ref in ids}
            result = result + [(None, [ref]) for ref in by_ref if ref not in grouped_refs]
        for label, ids in result:
            members = [by_ref[ref] for ref in ids]
            if count_sessions(members) >= (1 if mode in SINGLETON_MODES else 2):
                clusters.append(build_cluster(sorted(members, key=lambda m: m['date']), label=label))
            else:
                single += 1

    merge_review_themes(clusters, by_kind.get('review', []))

    ext = {}
    for e in by_kind.get('release', []):
        ext.setdefault(e['session'].split(':')[1], []).append(e)
    for repo, members in ext.items():
        clusters.append(build_cluster(members, key=['external', repo]))
    capped = []
    per_pattern = Counter()
    for c in sorted(clusters, key=lambda c: -c['n_sessions']):
        if c['pattern'] == 'info_gap' or per_pattern[c['pattern']] < args.top:
            capped.append(c)
            per_pattern[c['pattern']] += 1
    dropped = len(clusters) - len(capped)
    write_jsonl(os.path.join(d, 'clusters.jsonl'), capped)
    receipt('cluster', 'partial' if failed else 'ok',
            {'in': len(events), 'out': len(capped), 'failed': failed, 'skipped': single + dropped},
            ['clusters.jsonl'], tokens=_tokens['n'], note=f'分组 {len(batches)} 批（失败 {failed} 批）；超出 top {dropped}')


# ---------- 蜂群调用 ----------

_tok_lock = threading.Lock()
_tokens = {'n': 0}
USAGE: dict[str, str | None] = {'path': None, 'stage': None}  # map_/verify 设置；每次调用追加一行到 usage.jsonl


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


def swarm(jobs, fn, out_path, budget, *, concurrency=CONCURRENCY):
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

    with cf.ThreadPoolExecutor(concurrency) as ex:
        list(ex.map(wrap, todo))
    return list(done.values()), len(todo), stopped


def group(mode, entries):
    """按同一缺陷、批评或流程分组；失败返回 None。"""
    ids = {e['id'] for e in entries}

    def check(out):
        seen = set()
        for g in out['groups']:
            if len(set(g['ids'])) != len(g['ids']) or set(g['ids']) - ids or seen & set(g['ids']):
                raise ValueError('分组引用了不存在或重复的 id')
            seen |= set(g['ids'])
    out, model, errs = call_chain(GROUP_PROMPT, {'mode': mode, 'entries': entries}, check)
    if out is None:
        print(f'WARN group {mode} 失败: {errs}', file=sys.stderr)
        return None
    return [(g['label'], g['ids']) for g in out['groups'] if mode in SINGLETON_MODES or len(g['ids']) >= 2]


# ---------- ③ map ----------

def map_(args):
    d = run_dir(args)
    USAGE.update(path=os.path.join(d, 'usage.jsonl'), stage='map')
    clusters = read_jsonl(os.path.join(d, 'clusters.jsonl'))
    jobs = [{'key': c['cluster_id'], 'c': c} for c in clusters]
    landing = get_landing()

    def direct_review_theme(c):
        theme = c.get('theme')
        if not theme or c['pattern'] != 'ai_review' or c['n_sessions'] < 2:
            return None
        cards = {
            'suspend_allocation': (
                '挂起/通知路径分配覆盖',
                '评审反复涉及挂起、通知或 noexcept 路径的分配边界，当前测试覆盖不足。',
                '补定向测试覆盖挂起/通知路径的分配与 noexcept 边界',
                '相关协程测试与实现模块',
                '评审反复指出挂起、通知或 noexcept 路径的分配边界，当前覆盖不足。',
                '补测试覆盖这些路径的分配与 noexcept 边界，落到相关协程测试与实现模块。',
                '减少分配边界回归和同类评审返工。',
                '增加定向测试维护成本，未发现明显副作用。',
                '先定位相关协程测试与实现模块中的挂起、通知路径。',
                '定向测试覆盖边界并补充通过证据。'),
            'wake_window': (
                '登记复查丢唤醒窗口',
                '评审涉及登记与容量复查不在同一临界区的唤醒窗口，需要保留回归覆盖。',
                '补登记与容量复查同临界区的丢唤醒回归测试',
                '相关网络等待实现与测试',
                '评审反复指出登记与容量复查之间存在丢唤醒窗口，需要保留回归覆盖。',
                '补同一临界区的丢唤醒回归测试，落到相关网络等待实现与测试。',
                '减少唤醒窗口回归和重复评审。',
                '增加回归测试维护成本，未发现明显副作用。',
                '先定位登记与容量复查的临界区及现有测试。',
                '回归测试覆盖窗口并补充通过证据。'),
        }
        if theme not in cards:
            return None
        title, summary, action, target, background, impact, benefit, side_effects, next_step, done_when = cards[theme]
        refs = list(c.get('all_event_refs', [event['ref'] for event in c['events']]))
        return {'prompt_version': 'map.v6', 'cluster_id': c['cluster_id'],
                'category': 'ai_review', 'title': title, 'summary': summary,
                'action': action, 'target': target, 'event_refs': refs,
                'background': background, 'impact': impact, 'benefit': benefit,
                'side_effects': side_effects, 'next_step': next_step, 'done_when': done_when,
                'layer': 'test', 'confidence': 'high',
                'reason': '评审主题已由独立缺陷词和跨提交证据确认', 'theme': theme}

    def direct_intervention(c):
        if c['pattern'] != 'info_gap' or not c['events']:
            return None
        parsed = []
        for event in c['events']:
            match = re.fullmatch(r'用户干预：(.*?)｜缺的信息：(.*?)｜建议落点：(.*)', event.get('text', ''))
            if not match:
                return None
            parsed.append((event, *(part.strip() for part in match.groups())))
        event, what, missing, landing_name = parsed[0]
        values = (what[:30], missing[:80], landing_name[:40])
        if any(not value or safe_text(value, len(value)) is None for value in values):
            return None
        if event.get('subject') == 'none':
            return {'prompt_version': 'map.v6', 'cluster_id': c['cluster_id'],
                    'category': 'insufficient', 'title': values[0], 'summary': values[1],
                    'action': '无', 'target': '待定', 'event_refs': [item[0]['ref'] for item in parsed],
                    'background': values[1], 'impact': '暂不安排改动，落点待定',
                    'benefit': '避免在证据不足时引入错误约束',
                    'side_effects': '未发现明显副作用', 'next_step': '补充发生场景和约束证据',
                    'done_when': '补齐证据后重新评估行动卡',
                    'layer': 'none', 'confidence': 'low', 'reason': 'trace 标记为不建议固化'}
        landing_path = next((item['path'] for item in landing if item['name'] == landing_name), '')
        target = f'{landing_name}（{landing_path}）' if landing_path else landing_name
        target = target[:60]
        if safe_text(target, len(target)) is None:
            return None
        action = f'把规则写入{landing_name}：{missing}'[:60]
        if safe_text(action, len(action)) is None:
            return None
        layer = {'rule': 'doc', 'prompt': 'skill', 'skill': 'skill',
                 'lint': 'lint_ci', 'config': 'none', 'none': 'none'}.get(event.get('subject'), 'doc')
        return {'prompt_version': 'map.v6', 'cluster_id': c['cluster_id'],
                'category': 'info_gap', 'title': values[0], 'summary': values[1],
                'action': action, 'target': target,
                'event_refs': [item[0]['ref'] for item in parsed], 'layer': layer, 'confidence': 'high',
                'background': values[1], 'impact': f'{action}，落点：{target}'[:160],
                'benefit': '减少同类人工干预和重复纠正',
                'side_effects': '新增规则需要维护，未发现明显副作用',
                'next_step': action, 'done_when': '规则已落点并有后续任务验证',
                'reason': 'trace 已确认用户在任务中纠正既有推进'}

    def one(job):
        c = job['c']
        if out := direct_review_theme(c):
            return {'key': c['cluster_id'], 'status': 'ok', 'model': None, 'errors': [],
                    'n_sessions': c['n_sessions'], 'kind': c['kind'], 'out': out}
        if out := direct_intervention(c):
            return {'key': c['cluster_id'], 'status': 'ok', 'model': None, 'errors': [],
                    'n_sessions': c['n_sessions'], 'kind': c['kind'], 'out': out}
        payload = {'cluster_id': c['cluster_id'], 'pattern': c['pattern'],
                   'group_label': c.get('label'), 'events': c['events'], 'landing': landing}
        allowed = ({'external_solution', 'external_news', 'irrelevant'} if c['pattern'] == 'external'
                   else {c['pattern'], 'irrelevant', 'insufficient'})
        check_refs = refs_check('event_refs', {e['ref'] for e in c['events']})

        def check(out):
            check_refs(out)
            if out['category'] not in allowed or out['cluster_id'] != c['cluster_id']:
                raise ValueError('类别与输入模式不符，或簇编号不一致')
            if any(safe_text(v, len(v)) is None for v in out.values() if isinstance(v, str)):
                raise ValueError('判定输出疑似含凭据')

        out, model, errs = call_chain(MAP_PROMPT, payload, check)
        if out and c['kind'] == 'change' and out['category'] == 'repeat_work':
            refs = [ref for ref in c.get('all_event_refs', [event['ref'] for event in c['events']])
                    if ref not in c.get('backup_refs', [])]
            if refs:
                out = dict(out, event_refs=refs, kind='change')
        if out and c.get('theme'):
            out = dict(out, theme=c['theme'],
                       event_refs=list(c.get('all_event_refs', [event['ref'] for event in c['events']])))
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
    return {e['ref']: e for name in ('events.jsonl', 'interventions.jsonl')
            for e in read_jsonl(os.path.join(d, name))}


def merge_items(rows, idx):
    """合并同一模式下同一流程/根因的候选：引用取并集，标题用组名，其余取事件最多的成员。"""
    # 其余模式已在 cluster 由模型分过组；全部候选一次合并实测超时（W2 69 条）。
    cand = [r for r in rows if r['out']['category'] in ('repeat_work', 'human_review', 'ai_review')]
    groups = group('items', [{'id': r['key'], 'text': f"{r['out']['category']}｜{r['out']['title']}：{r['out']['summary']}"} for r in cand]) \
        if len(cand) >= 2 else []
    if not groups:
        return rows, 0, groups is None
    by_key = {r['key']: r for r in rows}
    merged_keys, out_rows = set(), []
    for label, ids in groups:
        members = [by_key[i] for i in ids]
        if len({m['out']['category'] for m in members}) != 1 or len({m.get('kind') for m in members}) != 1:
            continue
        if members[0]['out']['category'] == 'ai_review' and len({m['out'].get('theme') for m in members}) != 1:
            continue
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


def min_refs(category):
    return 1 if category in ('human_review', 'info_gap') else 2


def card_ready(item):
    action = (item.get('action') or '').strip()
    target = (item.get('target') or '').strip()
    return bool(action and action not in ('无', '待定') and target and target != '待定')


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
        item = {'cluster_id': r['key'], 'independent_events': n, 'model': r['model'], 'kind': r.get('kind'),
                'merged_from': r.get('merged_from'), **o}
        if o['category'] in INTERNAL_PATTERNS and not card_ready(o):
            low.append(dict(item, low_reason='缺少可执行交付物或明确落点'))
            continue
        if o['category'].startswith('external'):
            ranked.append(item)
        elif o['category'] == 'insufficient' or n < min_refs(o['category']):
            low.append(item)
        else:
            ranked.append(item)
    ranked.sort(key=lambda x: (x['category'].startswith('external'), -x['independent_events']))
    selected, quota_low = [], []
    quota_patterns = ('repeat_work', 'ai_review')
    for category in INTERNAL_PATTERNS:
        category_rows = [row for row in ranked if row['category'] == category]
        if category not in quota_patterns:
            selected.extend(category_rows)
            continue
        if category == 'ai_review':
            selected.extend(row for row in category_rows if row.get('theme'))
            category_rows = [row for row in category_rows if not row.get('theme')]
        if category == 'repeat_work':
            category_rows.sort(key=lambda row: (row.get('kind') != 'change', -row['independent_events']))
        selected.extend(category_rows[:VERIFY_PER_PATTERN])
        for row in category_rows[VERIFY_PER_PATTERN:]:
            quota_low.append(dict(row, low_reason=f'超出{category}核实名额'))
    selected.extend(row for row in ranked if row['category'] not in INTERNAL_PATTERNS)
    ranked = selected
    low.extend(quota_low)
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
    out = {k: ev[k] for k in ('ref', 'source', 'date', 'scope', 'subject', 'paths', 'path') if k in ev}
    out['origin_ref'] = None
    if ev['source'] == 'session' and ev.get('msg_id'):
        con = sqlite3.connect(f'file:{STATE_DB}?mode=ro', uri=True)
        prev = con.execute("select content from messages where session_id=? and id<? and role='assistant' "
                           "and content!='' order by id desc limit 1", (ev['session'], ev['msg_id'])).fetchone()
        nxt = con.execute("select content from messages where session_id=? and id>? and role='assistant' "
                          "and content!='' order by id limit 1", (ev['session'], ev['msg_id'])).fetchone()
        text = ev['text']
        ctx = []
        if ev.get('kind') == 'intervention':
            raw = con.execute("select content from messages where session_id=? and id=? and role='user'",
                              (ev['session'], ev['msg_id'])).fetchone()
            ctx.append(f'复盘线索：{text}')
            text = (safe_text(clean_user_text(raw[0]), 600) or '[原文不可用]') if raw else '[原文不可用]'
        con.close()
        for label, row in (('助手上一条', prev), ('用户', None), ('助手回复', nxt)):
            if label == '用户':
                ctx.append(f'用户：{text}')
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
    elif len(selected) < min_refs(row['category']):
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
        if ref in covered_refs or ev['source'] in ('external', 'capability') or ev.get('kind') == 'correction':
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
    low = [r for r in read_jsonl(os.path.join(d, 'low.jsonl')) if r['category'] in (*INTERNAL_PATTERNS, 'automation', 'pitfall')
           and len({idx[ref]['session'] for ref in r['event_refs'] if ref in idx}) < min_refs(r['category'])]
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
    quota_skipped = 0
    quota_counts = Counter()
    limited = []
    for item in prepared:
        category = item[1]['category']
        if category == 'ai_review' and item[1].get('theme'):
            limited.append(item)
            continue
        if category not in ('repeat_work', 'ai_review'):
            limited.append(item)
            continue
        if quota_counts[category] >= VERIFY_PER_PATTERN:
            quota_skipped += 1
            continue
        quota_counts[category] += 1
        limited.append(item)
    prepared = limited
    with cf.ThreadPoolExecutor(CONCURRENCY) as executor:
        for start in range(0, len(prepared), CONCURRENCY):
            batch = prepared[start:start + CONCURRENCY]
            batch_rows, used, omitted = verify_batch(ledger, batch, idx, ordered_changes, now, revision, rules,
                                                      repositories, fix_cache, executor,
                                                      args.top - checked, args.budget)
            rows.extend(batch_rows)
            checked += used
            skipped += omitted
    return rows, skipped + quota_skipped


def verify_batch(ledger, batch, idx, ordered_changes, now, revision, rules, repositories, fix_cache,
                 executor, limit, budget):
    rows, jobs, skipped = [], [], 0
    for _, r, events in batch:
        direct = bool(r.get('theme')) or (r['category'] == 'info_gap' and r.get('model') is None)
        history = {i['issue_id']: i for i in ledger.find_history(r, events, exact_refs=direct)}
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
        direct_identity = 'same' if len(history) == 1 else 'new'
        direct_issue_id = next(iter(history)) if len(history) == 1 else None
        if r.get('theme'):
            out = {'prompt_version': 'verify.v6', 'verdict': 'confirmed',
                   'independent_refs': list(events), 'layer': r['layer'],
                   'later_change': None, 'why_not_higher': None,
                   'suggestion': r['action'][:80], 'false_positive_risk': None,
                   'reason': r['reason'][:60], 'identity': direct_identity, 'issue_id': direct_issue_id,
                   'scope': r['title'][:160], 'cause': r['summary'][:160],
                   'change': 'stable', 'covered_by': None, 'item_id': row['key']}
            state, issue, alert = resolve_candidate(ledger, r, out, events, history, fixes, per_item,
                                                    now, revision, payload)
            row.update(out=out, model=None, errors=[], disposition=state,
                       issue_id=issue['issue_id'] if issue else None, alert=alert)
            rows.append(row)
            continue
        if r['category'] == 'info_gap' and r.get('model') is None:
            out = {'prompt_version': 'verify.v6', 'verdict': 'confirmed',
                   'independent_refs': list(events), 'layer': r['layer'],
                   'later_change': None, 'why_not_higher': None,
                   'suggestion': r['action'][:80], 'false_positive_risk': None,
                   'reason': r['reason'][:60], 'identity': direct_identity, 'issue_id': direct_issue_id,
                   'scope': r['title'][:160], 'cause': r['summary'][:160],
                   'change': 'stable', 'covered_by': None, 'item_id': row['key']}
            state, issue, alert = resolve_candidate(ledger, r, out, events, history, fixes, per_item,
                                                    now, revision, payload)
            row.update(out=out, model=None, errors=[], disposition=state,
                       issue_id=issue['issue_id'] if issue else None, alert=alert)
            rows.append(row)
            continue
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
            if row['map']['category'] == 'repeat_work' and row['map'].get('kind') == 'change':
                out = dict(out, independent_refs=list(events))
            if row['map'].get('theme'):
                out = dict(out, independent_refs=list(events))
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


TYPE_NAMES = {'repeat_work': '重复劳动', 'human_review': '人工 review', 'ai_review': 'AI review',
              'info_gap': '人工干预'}


def select_top_rows(rows, limit, gap_line=None):
    queues = {category: [] for category in ('human_review', 'info_gap', 'repeat_work', 'gap', 'ai_review', 'other')}
    if gap_line:
        queues['gap'].append(gap_line)
    for row in rows:
        queues.get(row['map']['category'], queues['other']).append(row)
    return [queue[i] for i in range(limit) for queue in queues.values() if i < len(queue)][:limit]


def format_table_cell(value):
    return ' '.join(str(value).split()).replace('|', '&#124;')


def get_card_fields(row):
    out, item = row.get('out') or {}, row['map']
    return (TYPE_NAMES.get(item['category'], item['category']),
            out.get('suggestion') or item.get('action') or '见前次核实', item.get('target') or '待定')


def get_action_card_sections(row):
    """读取 map.v6 字段；旧 items/verified 产物使用稳定的报告 fallback。"""
    out, item = row.get('out') or {}, row['map']
    action = item.get('action') or '见前次核实'
    target = item.get('target') or '待定'
    return {
        'title': item.get('verified_title') or item.get('title') or '未命名行动卡',
        'background': item.get('background') or item.get('summary') or out.get('cause') or item.get('verified_summary') or '未记录背景',
        'impact': item.get('impact') or f'{action}；落到：{target}',
        'benefit': item.get('benefit') or '减少该类问题再次发生',
        'side_effects': item.get('side_effects') or '未记录明显副作用',
        'next_step': item.get('next_step') or out.get('suggestion') or action,
        'done_when': item.get('done_when') or '完成交付并补充验证证据',
    }


def group_gaps_by_repo(gaps):
    repos = {}
    for e in gaps:
        repos.setdefault(e['scope'], []).append(e)
    for entries in repos.values():
        entries.sort(key=lambda e: e['subject'])
        entries.sort(key=lambda e: e['date'], reverse=True)
    return repos


def format_gap_top(gaps):
    repos = group_gaps_by_repo(gaps)
    repo, entries = min(repos.items(), key=lambda pair: (-len(pair[1]), pair[0]))
    collections = sorted({e['collection'] for e in entries})
    suffix = '-'.join(re.findall(r'[a-z0-9]+', ' '.join(collections).lower()))[:20] or digest(collections)[:8]
    latest = entries[0]
    n = len(entries)
    action = format_table_cell(f"给 {repo} 接入 {n} 项（最新 {latest['subject']} {latest['date']}）")
    return f'| GAP-{suffix} | 落地缺口 | {action} | {format_table_cell(repo)} | {n} | 新增 |'


def render_gaps(gaps):
    lines = ['## 落地缺口']
    if not gaps:
        return lines + ['无']
    lines += ['| 仓库 | 未接入的能力（上线日期） | 数量 |', '|---|---|---|']
    for repo, entries in sorted(group_gaps_by_repo(gaps).items()):
        details = '、'.join(f"{e['subject']}（{e['date']}）" for e in entries)
        lines.append(f"| {format_table_cell(repo)} | {format_table_cell(details)} | {len(entries)} |")
    return lines


def render_traces(rows):
    lines = ['## 任务复盘']
    if not rows:
        return lines + ['无']
    lines += ['| 会话 | 任务 | 结果 | 干预 |', '|---|---|---|---|']
    for out in sorted(rows, key=lambda row: (-len(row['interventions']), row['session_id']))[:30]:
        sid = format_table_cell(out['session_id'][:24])
        task = format_table_cell(out['task'])
        lines.append(f"| {sid} | {task} | {out['outcome']} | {len(out['interventions'])} |")
    return lines


def render(args):
    d = run_dir(args)
    idx = event_index(d)
    with open(os.path.join(d, 'meta.json'), encoding='utf-8') as f:
        meta = json.load(f)
    ver = read_jsonl(os.path.join(d, 'verified.jsonl'))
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
    usage = read_jsonl(os.path.join(d, 'usage.jsonl'))
    calls = len(usage)
    fails = sum(not u['ok'] for u in usage) + int(state.get('ledger_error', False))
    n_clusters = len(read_jsonl(os.path.join(d, 'clusters.jsonl')))
    source_counts = ' / '.join(f"{name} {meta['by_source'].get(name, 0)}" for name in SOURCE_COUNTS.values())
    gaps = [e for e in idx.values() if e.get('kind') == 'gap']
    recent_gaps = [e for e in gaps if meta['window_start'] <= e['date'] <= meta['window_end']]
    top = select_top_rows(conf, 5, format_gap_top(recent_gaps) if recent_gaps else None)
    traces = [r['out'] for r in read_jsonl(os.path.join(d, 'traces.jsonl')) if r['status'] == 'ok']
    trace_meta_path = Path(d, 'trace-meta.json')
    trace_meta = json.loads(trace_meta_path.read_text(encoding='utf-8')) if trace_meta_path.exists() else {}
    counts = {kind: sum(r['disposition'] == kind for r in conf) for kind in labels}
    warning = ' · 核实不完整' if state['incomplete'] else ''
    prompt_versions = ' / '.join(read_prompt_schema(name)['$id'] for name in (MAP_PROMPT, VERIFY_PROMPT, GROUP_PROMPT, TRACE_PROMPT))
    L = [f"# 健康体检 · {os.path.basename(d)} · 新增 {counts['new']} 条 / 回归 {counts['regression']} 条 / 影响扩大 {counts['worsened']} 条{warning}{{FLAGS}}", '',
         f"> 窗口 {meta['window_start']}–{meta['window_end']}｜会话 {meta['sessions']}｜"
         f"复盘 {len(traces)}/{trace_meta.get('in', len(traces))} 会话｜缓存命中 {trace_meta.get('cache_hits', 0)}｜"
         f"干预 {sum(e.get('kind') == 'intervention' for e in idx.values())}｜"
         f"{source_counts}｜评审回看 {meta.get('review_window_start') or '—'}｜簇 {n_clusters}｜模型调用 {calls}｜失败 {fails}｜"
         f"prompt {prompt_versions}", f"> 未接入：{'、'.join(meta.get('not_connected', NOT_CONNECTED))}",
         '', '## 结论', '{CONCLUSION}', '', '## 需要你看的（Top 5）',
         '| # | 类型 | 做什么 | 落到哪 | 证据数 | 状态 |', '|---|---|---|---|---|---|']
    top_lines = []
    for r in top:
        if isinstance(r, str):
            top_lines.append(r)
            continue
        o, m = r.get('out') or {}, r['map']
        refs = o.get('independent_refs', m.get('event_refs', []))
        n = count_sessions(idx[ref] for ref in refs if ref in idx)
        kind, action, target = map(format_table_cell, get_card_fields(r))
        top_lines.append(f"| {r['issue_id']} | {kind} | {action} | {target} | {n or '沿用核实'} | {labels[r['disposition']]} |")
    L += top_lines or ['| — | — | 核实不完整 | — | — | — |' if state['incomplete'] else '| — | — | 无 | — | — | — |']
    L += ['', '## 行动卡']
    for r in conf:
        o, m = r.get('out') or {}, r['map']
        kind, action, target = get_card_fields(r)
        card = get_action_card_sections(r)
        refs = o.get('independent_refs', m.get('event_refs', []))
        ev = []
        for ref in refs:
            if ref not in idx:
                continue
            e = idx[ref]
            loc = e['session']
            if e['source'] == 'git':
                loc = f"{e.get('repo', e.get('scope', ''))} {e['sha'][:10]}"
            elif e['source'] == 'review':
                loc = f"{e['scope']} {e['path']}"
            elif e.get('msg_id') is not None:
                loc += f" #{e['msg_id']}"
            ev.append(f"`{ref}`（{e['source']} {loc}，{e['date']}）")
        evidence = '、'.join(ev) or '沿用台账已核实证据'
        L += [f"### [{r['issue_id']}] {card['title']}",
              '#### 标题', card['title'],
              '#### 背景', card['background'],
              '#### 影响范围', card['impact'],
              '#### 收益', card['benefit'],
              '#### 副作用与取舍', card['side_effects'],
              '#### 下一步与完成条件', f"- 下一步：{card['next_step']}",
              f"- 完成条件：{card['done_when']}",
              '#### 证据与状态', f'- 类型：{kind}', f'- 证据：{evidence}',
              f"- 状态：{labels[r['disposition']]}",
              f"- 机器状态：{r.get('status', 'unknown')} / {r.get('disposition', 'unknown')}", '']
    if not conf:
        L += ['无已核实的新发现。' if not state['incomplete'] else '本次未完成核实。', '']
    L += render_gaps(gaps) + [''] + render_traces(traces) + ['', '## 待处理（已证实，未修）']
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
            reason = r.get('low_reason') or f"独立事件 {r['independent_events']}，证据门限未满足"
            L.append(f"- {r['title']}（判定为 {r['category']}，{reason}）")
    if not weak and not any(r['cluster_id'] not in handled for r in low):
        L.append('无')
    L += ['', '## Token 消耗'] + usage_section(d, args.leader_session)
    L += ['', '## 本次运行异常', '{ANOMALIES}', '']
    md = '\n'.join(L)
    alerts = [(r['issue_id'], r['alert']) for r in top if not isinstance(r, str)]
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
    ap.add_argument('cmd', choices=['collect', 'trace', 'cluster', 'map', 'rank', 'verify', 'sample', 'render', 'deliver', 'decide'])
    ap.add_argument('--issue-id', help='decide：报告里的 HS 编号')
    ap.add_argument('--by', help='decide：决定人')
    ap.add_argument('--reason', help='decide：决定的依据，范围沿用该问题记录')
    ap.add_argument('--fixed-at', help='decide：记录已生效修复的 ISO 8601 时间（含时区），默认记录不修')
    ap.add_argument('--evidence', help='decide：已生效修复的证据引用，和 --fixed-at 一起提供')
    ap.add_argument('--run-dir')
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--until', type=dt.date.fromisoformat, metavar='YYYY-MM-DD', help='collect：含该日本地时间')
    ap.add_argument('--top', type=int, default=None)
    ap.add_argument('--threshold', type=float, default=0.3)
    ap.add_argument('--budget', type=int, default=1_500_000, help='本步模型调用 total_tokens 上限')
    ap.add_argument('--n', type=int, default=3)
    ap.add_argument('--seed', type=int, default=None)
    ap.add_argument('--force', action='store_true', help='deliver：同一目录已投递过也重投')
    ap.add_argument('--leader-session', help='cron 运行时传 leader 会话 id，按 state.db 计入它的 token')
    args = ap.parse_args()
    if args.top is None:
        args.top = 60 if args.cmd in ('cluster', 'verify') else 10
    {'collect': collect, 'trace': trace, 'cluster': cluster, 'map': map_, 'rank': rank, 'verify': verify,
     'sample': sample, 'render': render, 'deliver': deliver, 'decide': decide}[args.cmd](args)


if __name__ == '__main__':
    main()
