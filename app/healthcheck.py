"""Docker 健康检查：请求本机 /healthz，正常退出码 0，不正常退出码 1 并打印原因（docker inspect 里能看到）。

  python -m app.healthcheck

只用标准库，镜像里不用另装 curl。
"""

import sys
import urllib.error
import urllib.request

from .config import get_settings


def main() -> None:
    s = get_settings()
    host = "127.0.0.1" if s.http_host in ("0.0.0.0", "::", "") else s.http_host
    if ":" in host:
        host = f"[{host}]"  # IPv6 地址要加方括号
    url = f"http://{host}:{s.http_port}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            print(r.read().decode(errors="replace")[:300])
            sys.exit(0)
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}：{e.read().decode(errors='replace')[:300]}")
    except OSError as e:
        print(f"连不上 {url}：{e}")
    sys.exit(1)


if __name__ == "__main__":
    main()
