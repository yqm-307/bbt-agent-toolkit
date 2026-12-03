#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Adapted from bbt-framework scripts/ci/check_docs.py; see README.md.
"""检查 Markdown 本地链接，并按调用方提供的策略检查文档布局。"""

import argparse
import os
import re
import sys
from urllib.parse import unquote

# Markdown 行内链接 [text](target)、![alt](target)，以及引用定义 [label]: target
INLINE_LINK_RE = re.compile(r'!?\[[^\]\n]*\]\(\s*([^)]*?)\s*\)')
REF_DEF_RE = re.compile(r'^\s{0,3}\[[^\]\n]+\]:\s*(\S+)')
FENCE_RE = re.compile(r'^\s*(```|~~~)')
SCHEME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*:')
ADR_PREFIX_RE = re.compile(r'^(\d{4})-')

DEFAULT_SKIP_DIRS = {'.git', '.svn', '.hg', 'node_modules', '__pycache__'}


def _rel(root, path):
    return os.path.relpath(path, root).replace(os.sep, '/')


def _link_path(raw):
    """把 Markdown 链接目标归一化为本地路径；外部链接/纯锚点返回 None。"""
    s = raw.strip()
    if not s:
        return None
    if s.startswith('<'):
        end = s.find('>')
        s = s[1:end] if end != -1 else s[1:]
    else:
        s = s.split()[0]
    if not s or s.startswith('#') or s.startswith('//'):
        return None
    if SCHEME_RE.match(s):  # http:、mailto:、tel: 等
        return None
    s = s.split('#', 1)[0].split('?', 1)[0]
    if not s:
        return None
    return unquote(s)


def _check_links(md_abs, md_rel, violations):
    in_fence = False
    fence_mark = ''
    base = os.path.dirname(md_abs)
    try:
        f = open(md_abs, encoding='utf-8', errors='replace')
    except OSError as e:
        violations.append((md_rel, 1, '无法读取文件: %s' % e))
        return
    with f:
        for lineno, line in enumerate(f, 1):
            m = FENCE_RE.match(line)
            if m:
                mark = m.group(1)
                if not in_fence:
                    in_fence, fence_mark = True, mark
                elif line.lstrip().startswith(fence_mark):
                    in_fence = False
                continue
            if in_fence:
                continue
            targets = [lm.group(1) for lm in INLINE_LINK_RE.finditer(line)]
            rm = REF_DEF_RE.match(line)
            if rm:
                targets.append(rm.group(1))
            for raw in targets:
                target = _link_path(raw)
                if target is None:
                    continue
                dest = os.path.normpath(os.path.join(base, target))
                if not os.path.exists(dest):
                    violations.append(
                        (md_rel, lineno,
                         '相对链接目标不存在: %s' % target))


def _noise_hit(subject, name_patterns):
    for rx, label in name_patterns:
        if rx.search(subject):
            return label
    return None


def _check_docs_names(root, name_patterns, adr_dir, skip_dirs, violations):
    docs = os.path.join(root, 'docs')
    if not os.path.isdir(docs):
        return
    for dirpath, dirnames, filenames in os.walk(docs):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        relative_parts = tuple(os.path.relpath(dirpath, root).split(os.sep))
        in_decisions = adr_dir is not None and relative_parts[:len(adr_dir)] == adr_dir
        for d in dirnames:
            hit = _noise_hit(d, name_patterns)  # 目录名用全名
            if hit:
                violations.append((
                    _rel(root, os.path.join(dirpath, d)), 1,
                    '目录名含过程编号（%s）: %s' % (hit, d)))
        for name in sorted(filenames):
            subject = os.path.splitext(name)[0]
            if in_decisions:
                m = ADR_PREFIX_RE.match(subject)
                if m:  # ADR 的 NNNN- 前缀例外，编号唯一性另行检查
                    subject = subject[m.end():]
            hit = _noise_hit(subject, name_patterns)
            if hit:
                violations.append((
                    _rel(root, os.path.join(dirpath, name)), 1,
                    '文件名含过程编号（%s）: %s' % (hit, name)))


def _check_adr_numbers(root, adr_dir, violations):
    dec = os.path.join(root, *adr_dir)
    if not os.path.isdir(dec):
        return
    seen = {}
    for name in sorted(os.listdir(dec)):
        if not name.endswith('.md'):
            continue
        m = ADR_PREFIX_RE.match(name)
        if m:
            seen.setdefault(m.group(1), []).append(name)
    for num, files in sorted(seen.items()):
        for dup in files[1:]:
            violations.append((
                _rel(root, os.path.join(dec, dup)), 1,
                'ADR 编号 %s 重复（另见 %s）' % (num, _rel(root, os.path.join(dec, files[0])))))


def _check_readme(root, readme_max, violations):
    path = os.path.join(root, 'README.md')
    if not os.path.isfile(path):
        return
    with open(path, encoding='utf-8', errors='replace') as f:
        n = sum(1 for _ in f)
    if n > readme_max:
        violations.append((
            'README.md', readme_max + 1,
            'README 行数 %d 超过上限 %d' % (n, readme_max)))


def check(root, readme_max=None, *, name_patterns=(), adr_dir=None, exclude_dirs=()):
    """对 root 执行全部检查，返回 (path, line, reason) 列表。"""
    violations = []
    skip_dirs = DEFAULT_SKIP_DIRS.union(exclude_dirs)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs)
        for name in sorted(filenames):
            if name.endswith('.md'):
                p = os.path.join(dirpath, name)
                _check_links(p, _rel(root, p), violations)
    if name_patterns:
        _check_docs_names(root, name_patterns, adr_dir, skip_dirs, violations)
    if adr_dir is not None:
        _check_adr_numbers(root, adr_dir, violations)
    if readme_max is not None:
        _check_readme(root, readme_max, violations)
    violations.sort(key=lambda v: (v[0], v[1]))
    return violations


def main(argv=None, *, readme_default=None, name_patterns=(), adr_dir=None, exclude_dirs=()):
    ap = argparse.ArgumentParser(description='检查 Markdown 文档')
    ap.add_argument('--root', required=True, help='仓库根目录')
    ap.add_argument('--readme-max', type=int, default=readme_default,
                    help='README.md 行数上限（默认：%(default)s）')
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print('check_docs: 根目录不存在: %s' % args.root, file=sys.stderr)
        return 2
    violations = check(root, args.readme_max, name_patterns=name_patterns,
                       adr_dir=adr_dir, exclude_dirs=exclude_dirs)
    for path, line, reason in violations:
        print('%s:%d: %s' % (path, line, reason))
    return 1 if violations else 0


if __name__ == '__main__':
    sys.exit(main())
