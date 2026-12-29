import os
from pathlib import Path
import stat

temporary = Path(os.environ['RUNNER_TEMP']).resolve()
root = temporary / 'kernel-cache'
if root.is_symlink() or root.resolve().parent != temporary:
    raise SystemExit('Unexpected recovery cache location')
entries = []
total = 0
for directory, children, names in os.walk(root, followlinks=False):
    for name in names:
        path = Path(directory) / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        total += info.st_size
        if path.relative_to(root).parts[0] == 'cas':
            entries.append((info.st_mtime_ns, path, info.st_size))
removed = 0
for _, path, size in sorted(entries):
    if total <= 2_000_000_000:
        break
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    total -= size
    removed += 1
print(f'Recovery cache: at most {total:,} bytes retained; {removed:,} old blobs removed')
