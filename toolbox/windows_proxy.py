"""Windows user proxy environment and anonymous HTTPS diagnostics."""
import ctypes
import json
import os
from urllib.parse import urlsplit

from . import gateway, wsl_agent
from .settings import save_settings, settings_path

KEYS = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY')


def read_environment(machine=False):
    import winreg
    root = winreg.HKEY_LOCAL_MACHINE if machine else winreg.HKEY_CURRENT_USER
    path = r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment' if machine else 'Environment'
    values = {}
    with winreg.OpenKey(root, path) as key:
        for name in KEYS:
            try:
                value, kind = winreg.QueryValueEx(key, name)
                values[name] = [value, kind]
            except FileNotFoundError:
                values[name] = None
    return values


def write_environment(values):
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, 'Environment', 0, winreg.KEY_SET_VALUE) as key:
        for name, entry in values.items():
            if entry is None:
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
                os.environ.pop(name, None)
            else:
                winreg.SetValueEx(key, name, 0, entry[1], entry[0])
                os.environ[name] = entry[0]


def notify_environment():
    from ctypes import wintypes
    send = ctypes.WinDLL('user32', use_last_error=True).SendMessageTimeoutW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR,
                     wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    send.restype = wintypes.LPARAM
    result = ctypes.c_size_t()
    return bool(send(0xffff, 0x001A, 0, 'Environment', 2, 3000, ctypes.byref(result)))


def endpoint(candidate):
    host = candidate.get('address') or candidate['host']
    host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(host, host)
    upstream = gateway.validate_upstream(dict(host=host, port=candidate['port'], protocol=candidate['protocol']))
    scheme = 'socks5h' if upstream['protocol'] == 'socks5' else upstream['protocol']
    authority = gateway.authority(host, upstream['port'])
    return upstream, scheme + '://' + authority


def sync(candidate):
    upstream, url = endpoint(candidate)
    test = wsl_agent.network_test(upstream)
    if not test['ok']:
        raise RuntimeError('Windows 代理验证失败，用户环境变量未更新。')
    before = read_environment()
    after = {name: [url, 1] for name in KEYS}
    if before != after:
        path = settings_path().with_name('windows-proxy-backup.json')
        previous = path.read_bytes() if path.exists() else None
        save_settings(dict(before=before, after=after), path)
        try:
            write_environment(after)
        except OSError:
            write_environment(before)
            if previous is None:
                path.unlink()
            else:
                path.write_bytes(previous)
            raise
    # A no-op connection also refreshes the launcher's inherited environment.
    os.environ.update({name: url for name in KEYS})
    notified = notify_environment()
    note = '请完全退出并重新打开桌面应用。' if notified else 'Windows 环境通知未送达，请注销后重新登录 Windows。'
    return dict(ok=True, url=url, message='Windows 用户代理已同步。' + note)


def restore():
    path = settings_path().with_name('windows-proxy-backup.json')
    if not path.exists():
        return dict(message='没有 Windows 用户代理备份。')
    saved = json.loads(path.read_text(encoding='utf-8'))
    if read_environment() != saved['after']:
        raise RuntimeError('Windows 用户代理已被其他程序修改，请核对后再恢复。')
    try:
        write_environment(saved['before'])
    except OSError:
        write_environment(saved['after'])
        raise
    path.unlink()
    notified = notify_environment()
    return dict(message='已恢复上次 Windows 用户代理。' + (
        '请重新打开桌面应用。' if notified else '请注销后重新登录 Windows。'))


def check():
    user, machine = read_environment(), read_environment(machine=True)
    rows, urls = [], set()
    for name in KEYS:
        entry = user[name] if user[name] is not None else machine[name]
        value = entry[0] if entry else ''
        # Use the Windows environment after a fresh login, excluding stale parent values.
        from .app_checks import safe_proxy
        rows.append(name + ' = ' + (safe_proxy(value) if value else '未设置'))
        if value:
            urls.add(value)
        if os.environ.get(name, '') != value:
            rows.append(name + ' 与本进程继承值不同，已启动的应用可能仍持有旧值。')
    for value in sorted(urls):
        try:
            parsed = urlsplit(value)
            if parsed.username or parsed.password:
                raise ValueError('需要认证')
            upstream = gateway.validate_upstream(dict(host=parsed.hostname, port=parsed.port,
                protocol='socks5' if parsed.scheme == 'socks5h' else parsed.scheme))
            for host in ('example.com', 'auth.openai.com'):
                try:
                    with gateway.open_tunnel(upstream, host, 443, timeout=8) as sock:
                        status = wsl_agent.tls_get(sock, host, 8)
                    rows.append(host + ' · HTTPS ' + str(status))
                except (OSError, ValueError):
                    rows.append(host + ' · 代理、TLS 或网络连接失败')
        except (ValueError, TypeError):
            rows.append('该代理地址无法自动检测。')
    rows.append('检测使用匿名请求。HTTP 403 表示站点拒绝本次请求，登录状态需在应用中确认。')
    return dict(message='\n'.join(rows))
