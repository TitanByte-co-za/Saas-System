#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd -- "$(dirname -- "$0")" && pwd)"
TARGET_REPO="/workspace/Saas-System"
if [ "$#" -gt 0 ]; then TARGET_REPO="$1"; fi
python3 - "$HERE/skills-manifest.json" "$TARGET_REPO" <<'PY'
import hashlib,json,pathlib,re,sys
manifest_path=pathlib.Path(sys.argv[1])
if manifest_path.is_symlink(): raise SystemExit('FAIL: manifest is a symlink.')
m=json.loads(manifest_path.read_text(encoding='utf-8'))
repo=pathlib.Path(sys.argv[2]).resolve(strict=True)
skills=m.get('skills',[])
if len(skills)!=709 or len({s.get('name') for s in skills})!=709:
    raise SystemExit('FAIL: expected 709 distinct input skill names.')
approved=[s for s in skills if s.get('approved_for_install') is True]
problems=[]
for s in skills:
    installed=s.get('installation_status')=='installed'
    if installed and (s.get('approved_for_install') is not True or s.get('enabled_in_source') is not True):
        problems.append(s['name']+': disabled, unknown, or unapproved skill marked installed')
    if installed and (s.get('security_review_status')!='pass' or s.get('license_status')!='approved'):
        problems.append(s['name']+': review/license not approved but marked installed')
    if not installed: continue
    rel=s.get('install_directory')
    if not rel or rel in ('.','..') or pathlib.Path(rel).name!=rel:
        problems.append(s.get('name','?')+': unsafe install directory'); continue
    root=repo/'.agents'/'skills'
    dest=root/rel
    if dest.is_symlink() or root.is_symlink() or (repo/'.agents').is_symlink():
        problems.append(s['name']+': symlink in install path'); continue
    try: resolved=dest.resolve(strict=True)
    except OSError:
        problems.append(s['name']+': installed directory missing'); continue
    if root.resolve(strict=True) not in resolved.parents:
        problems.append(s['name']+': path escapes .agents/skills'); continue
    actual={}
    for f in dest.rglob('*'):
        if f.is_symlink(): problems.append(s['name']+': symlink in bundle'); break
        if f.is_file(): actual[f.relative_to(dest).as_posix()]=hashlib.sha256(f.read_bytes()).hexdigest()
        elif not f.is_dir(): problems.append(s['name']+': special file in bundle'); break
    if actual!=s.get('file_sha256'):
        problems.append(s['name']+': file/hash inventory mismatch')
    if 'SKILL.md' not in actual:
        problems.append(s['name']+': SKILL.md missing')
    else:
        text=(dest/'SKILL.md').read_text(encoding='utf-8')
        fm=re.match(r'^---\s*\n(.*?)\n---(?:\n|$)',text,re.S)
        name=re.search(r'^name:\s*([^\s#]+)\s*$',fm.group(1),re.M) if fm else None
        expected=s.get('skill_yaml_name')
        if not name or not name.group(1).strip('"\'') or (expected and name.group(1).strip('"\'')!=expected):
            problems.append(s['name']+': frontmatter name invalid or disagrees with manifest')
for s in approved:
    if s.get('installation_status')!='installed':
        problems.append(s['name']+': approved but not installed')
verified=sum(1 for s in skills if s.get('installation_status')=='installed')
print(f'Manifest names: {len(skills)}; approved: {len(approved)}; verified installed records: {verified}.')
if problems:
    print('FAIL: '+str(len(problems))+' installation checks failed.')
    for x in problems[:20]: print(' - '+x)
    raise SystemExit(2)
if not approved:
    print('INCOMPLETE: no bundles were approved; nothing is claimed installed.')
    raise SystemExit(2)
print('PASS: every approved skill exists under repo .agents/skills and matches recorded file hashes.')
PY
