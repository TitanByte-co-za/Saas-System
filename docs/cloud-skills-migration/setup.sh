#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd -- "$(dirname -- "$0")" && pwd)"
TARGET_REPO="/workspace/Saas-System"
if [ "$#" -gt 0 ]; then TARGET_REPO="$1"; fi
"$HERE/dependencies.sh"
python3 - "$HERE" "$TARGET_REPO" <<'PY'
import hashlib,json,os,pathlib,re,shutil,sys,tempfile,uuid
base=pathlib.Path(sys.argv[1]).resolve(strict=True)
repo=pathlib.Path(sys.argv[2]).resolve(strict=True)
manifest_path=base/'skills-manifest.json'
if manifest_path.is_symlink(): raise SystemExit('BLOCKED: manifest is a symlink.')
m=json.loads(manifest_path.read_text(encoding='utf-8'))
if not (repo/'.git').exists():
    raise SystemExit('BLOCKED: target is not a Git checkout: '+str(repo))
requested=[s for s in m['skills'] if s.get('approved_for_install') is True]
for s in requested:
    if s.get('enabled_in_source') is not True:
        raise SystemExit('BLOCKED: enabled state is not explicitly true for '+s['name'])
    if s.get('install_kind')!='standalone':
        raise SystemExit('BLOCKED: only standalone bundles may use this installer: '+s['name'])
    if s.get('security_review_status')!='pass' or s.get('license_status')!='approved':
        raise SystemExit('BLOCKED: security/license review not approved for '+s['name'])
if not requested:
    print('BLOCKED: no explicitly approved, pinned standalone bundles are available; nothing was installed.',file=sys.stderr)
    print('Codex repository-local discovery path: '+str(repo/'.agents'/'skills'),file=sys.stderr)
    raise SystemExit(2)
source_root=base/'approved-bundles'
if source_root.is_symlink() or not source_root.is_dir():
    raise SystemExit('BLOCKED: approved-bundles directory missing or symlinked.')
source_root=source_root.resolve(strict=True)
if base not in source_root.parents:
    raise SystemExit('BLOCKED: approved-bundles escapes package root.')
def safe_relative(root, rel):
    q=pathlib.PurePosixPath(rel or '')
    if q.is_absolute() or not q.parts or any(x in ('','.','..') for x in q.parts):
        raise SystemExit('BLOCKED: unsafe relative path: '+str(rel))
    raw=root
    for part in q.parts:
        raw=raw/part
        if raw.is_symlink(): raise SystemExit('BLOCKED: symlink path component: '+str(raw))
    resolved=raw.resolve(strict=True)
    if root not in resolved.parents:
        raise SystemExit('BLOCKED: path escapes approved root: '+str(rel))
    return resolved
def inventory(path):
    result={}
    for f in sorted(path.rglob('*')):
        if f.is_symlink(): raise SystemExit('BLOCKED: symlink in bundle: '+str(f))
        if f.is_file():
            rel=f.relative_to(path).as_posix()
            result[rel]=hashlib.sha256(f.read_bytes()).hexdigest()
        elif not f.is_dir():
            raise SystemExit('BLOCKED: special file in bundle: '+str(f))
    return result
prepared=[]; used_dirs=set(); used_names=set()
for s in requested:
    repo_url=s.get('source_repository')
    rev=s.get('source_commit')
    dirname=s.get('install_directory')
    hashes=s.get('file_sha256')
    if not repo_url or not rev or not re.fullmatch(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})',rev):
        raise SystemExit('BLOCKED: source repository or immutable commit missing/invalid for '+s['name'])
    if not dirname or dirname in ('.','..') or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9._-]*',dirname) or dirname in used_dirs:
        raise SystemExit('BLOCKED: unsafe/colliding install_directory for '+s['name'])
    used_dirs.add(dirname)
    if not isinstance(hashes,dict) or not hashes or any(not re.fullmatch(r'[0-9a-f]{64}',str(v)) for v in hashes.values()):
        raise SystemExit('BLOCKED: file hash inventory missing/invalid for '+s['name'])
    for key in hashes:
        q=pathlib.PurePosixPath(key)
        if q.is_absolute() or not q.parts or any(x in ('','.','..') for x in q.parts):
            raise SystemExit('BLOCKED: unsafe file hash path for '+s['name'])
    src=safe_relative(source_root,s.get('source_bundle_path'))
    actual=inventory(src)
    if actual!=hashes or 'SKILL.md' not in actual:
        raise SystemExit('BLOCKED: file inventory/hash mismatch or missing SKILL.md for '+s['name'])
    text=(src/'SKILL.md').read_text(encoding='utf-8')
    fm=re.match(r'^---\s*\n(.*?)\n---(?:\n|$)',text,re.S)
    if not fm:
        raise SystemExit('BLOCKED: invalid SKILL.md frontmatter for '+s['name'])
    name=re.search(r'^name:\s*([^\s#]+)\s*$',fm.group(1),re.M)
    description=re.search(r'^description:\s*(\S.*)$',fm.group(1),re.M)
    expected=s.get('skill_yaml_name')
    if not name or not description or not description.group(1).strip():
        raise SystemExit('BLOCKED: SKILL.md name/description metadata missing for '+s['name'])
    yaml_name=name.group(1).strip('"\'')
    if expected and yaml_name!=expected:
        raise SystemExit('BLOCKED: SKILL.md name disagrees with manifest for '+s['name'])
    if yaml_name in used_names:
        raise SystemExit('BLOCKED: unresolved duplicate installed skill name: '+yaml_name)
    used_names.add(yaml_name)
    prepared.append((s,src,actual,yaml_name))
agents=repo/'.agents'
if agents.is_symlink(): raise SystemExit('BLOCKED: repository .agents is a symlink.')
skill_root=agents/'skills'
if skill_root.is_symlink(): raise SystemExit('BLOCKED: repository .agents/skills is a symlink.')
repo_real=repo.resolve(strict=True)
existing_names={}
if skill_root.exists():
    for old in skill_root.iterdir():
        if old.is_symlink(): raise SystemExit('BLOCKED: symlink already exists under .agents/skills: '+str(old))
        if not old.is_dir(): continue
        old_skill=old/'SKILL.md'
        if old_skill.is_file():
            old_text=old_skill.read_text(encoding='utf-8')
            old_fm=re.match(r'^---\s*\n(.*?)\n---(?:\n|$)',old_text,re.S)
            old_name=re.search(r'^name:\s*([^\s#]+)\s*$',old_fm.group(1),re.M) if old_fm else None
            if old_name: existing_names.setdefault(old_name.group(1).strip('"\''),[]).append(old)
for s,src,hashes,yaml_name in prepared:
    dest=skill_root/s['install_directory']
    if repo_real not in dest.resolve(strict=False).parents:
        raise SystemExit('BLOCKED: destination escapes repository: '+str(dest))
    if dest.is_symlink(): raise SystemExit('BLOCKED: destination is a symlink: '+str(dest))
    if dest.exists() and inventory(dest)!=hashes:
        raise SystemExit('BLOCKED: existing destination differs; preserved: '+str(dest))
    for old in existing_names.get(yaml_name,[]):
        if old!=dest:
            raise SystemExit('BLOCKED: installed skill name conflict requires explicit resolution: '+yaml_name)
# All source and destination conflicts are checked before any write.
agents.mkdir(exist_ok=True)
skill_root.mkdir(exist_ok=True)
stage=agents/('.skill-stage-'+uuid.uuid4().hex)
stage.mkdir()
created=[]
try:
    staged=[]
    for s,src,hashes,yaml_name in prepared:
        dest=skill_root/s['install_directory']
        if dest.exists():
            staged.append((s,dest,hashes,False)); continue
        candidate=stage/s['install_directory']
        shutil.copytree(src,candidate,symlinks=False)
        if inventory(candidate)!=hashes:
            raise SystemExit('BLOCKED: staged copy failed hash verification for '+s['name'])
        staged.append((s,candidate,hashes,True))
    for s,candidate,hashes,is_new in staged:
        dest=skill_root/s['install_directory']
        if is_new:
            # Linux renameat2(RENAME_NOREPLACE) avoids replacing a destination
            # created after the preflight check. Fail closed if unavailable.
            import ctypes,errno
            libc=ctypes.CDLL(None,use_errno=True)
            renameat2=getattr(libc,'renameat2',None)
            if renameat2 is None: raise SystemExit('BLOCKED: atomic no-replace renameat2 is unavailable.')
            renameat2.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
            renameat2.restype=ctypes.c_int
            if renameat2(-100,os.fsencode(candidate),-100,os.fsencode(dest),1)!=0:
                e=ctypes.get_errno()
                if e==errno.EEXIST: raise SystemExit('BLOCKED: destination appeared during install; preserved: '+str(dest))
                raise OSError(e,os.strerror(e),str(dest))
            created.append(dest)
    for s,src,hashes,yaml_name in prepared:
        s['installation_status']='installed'
        s['installed_path']=str(skill_root/s['install_directory'])
    fd,tmp_name=tempfile.mkstemp(prefix='.skills-manifest-',dir=base)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as out: out.write(json.dumps(m,indent=2,ensure_ascii=False)+'\n')
        os.replace(tmp_name,manifest_path)
    finally:
        if os.path.exists(tmp_name): os.unlink(tmp_name)
except BaseException:
    for dest in reversed(created):
        if dest.exists() and not dest.is_symlink(): shutil.rmtree(dest)
    raise
finally:
    if stage.exists() and not stage.is_symlink(): shutil.rmtree(stage)
print('Installed or verified '+str(len(prepared))+' reviewed standalone bundle(s) under '+str(skill_root))
PY
