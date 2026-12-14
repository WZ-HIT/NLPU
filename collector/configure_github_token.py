"""Interactively validate and save a GitHub token without echo or shell history."""
import argparse
from getpass import getpass
import os
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--path', type=Path,
                        default=Path.home() / '.config/nlpu/github-token')
    args = parser.parse_args()
    token = getpass('粘贴新 GitHub token（输入不显示），然后按 Enter：').strip()
    if not token:
        print('输入为空，未修改旧文件。')
        return 2
    request = Request('https://api.github.com/user', headers={
        'Authorization': 'Bearer ' + token,
        'User-Agent': 'nlpu-credential-setup',
        'Accept': 'application/vnd.github+json'})
    try:
        with urlopen(request, timeout=30) as response:
            response.read()
    except HTTPError as exc:
        print(f'认证失败：HTTP {exc.code}，未修改旧文件。')
        return 2
    except (URLError, TimeoutError):
        print('网络连接失败，未修改旧文件，请稍后重试。')
        return 2
    path = args.path.expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(token + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    print(f'认证通过，已保存到 {path}（权限 600）。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
