"""Download images from allow-listed host stations with aria2c; trust only our own hash."""

import asyncio
import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from app.images.store import InvalidImage, hash_file

USER_AGENT = "kvmconsole-image-fetch"

ARIA2_ARGS = (
    "--no-conf=true",
    "--enable-rpc=false",
    "--check-certificate=true",
    "--auto-file-renaming=false",
    "--allow-overwrite=true",
    "--file-allocation=none",
    "--max-connection-per-server=8",
    "--split=8",
    "--min-split-size=16M",
    "--connect-timeout=30",
    "--timeout=60",
    "--max-tries=5",
    "--retry-wait=10",
    "--summary-interval=0",
    "--console-log-level=warn",
    "--download-result=hide",
    f"--user-agent={USER_AGENT}",
)


def _check_host(url: str, hosts: set[str]) -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise InvalidImage("only http(s) URLs are accepted")
    if parts.username or parts.password:
        raise InvalidImage("credentials in the URL are not accepted")
    if not hosts:
        raise InvalidImage("no image source hosts are configured")
    if parts.hostname.lower() not in hosts:
        raise InvalidImage(f"host {parts.hostname} is not an allowed image source")


def check_source(url: str, allowed_hosts: list[str]) -> str:
    _check_host(url, {host.lower() for host in allowed_hosts})
    return url


class _NoRedirect(HTTPRedirectHandler):

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def check_redirects(url: str, allowed_hosts: list[str], max_hops: int = 5) -> str:
    hosts = {host.lower() for host in allowed_hosts}
    opener = build_opener(ProxyHandler({}), _NoRedirect)
    current = url
    for _ in range(max_hops + 1):
        _check_host(current, hosts)
        request = Request(current, method="GET", headers={"User-Agent": USER_AGENT})  # noqa: S310
        location = None
        try:
            with opener.open(request, timeout=10) as response:
                if not 200 <= response.status < 300:
                    raise InvalidImage(f"image source probe returned HTTP {response.status}")
                location = response.headers.get("Location")
        except HTTPError as exc:
            if exc.code not in {301, 302, 303, 307, 308}:
                raise InvalidImage(f"image source probe returned HTTP {exc.code}") from exc
            if not exc.headers.get("Location"):
                raise InvalidImage(f"redirect {exc.code} without Location") from exc
            location = exc.headers["Location"]
        except (URLError, OSError, TimeoutError) as exc:
            raise InvalidImage(f"image source probe failed: {exc}") from exc
        if not location:
            return current
        current = urljoin(current, location)
    raise InvalidImage("too many redirects from image source")


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


class FetchError(Exception):
    pass


async def run_aria2(
    aria2c: str,
    url: str,
    part_path: Path,
    expected_sha256: str | None,
    timeout_seconds: float,
    on_tick: Callable[[int], object],
    tick_seconds: float = 5.0,
) -> None:
    args = [
        aria2c,
        *ARIA2_ARGS,
        f"--dir={part_path.parent}",
        f"--out={part_path.name}",
    ]
    if expected_sha256:
        args.append(f"--checksum=sha-256={expected_sha256}")
        args.append("--continue=true")
    else:
        args.append("--continue=false")
        args.append("--remove-control-file=true")
    args += ["--", url]
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
    except OSError as exc:
        raise FetchError(f"cannot start downloader: {exc.strerror or exc}") from exc

    async def watch() -> None:
        while True:
            await asyncio.sleep(tick_seconds)
            size = await asyncio.to_thread(_size, part_path)
            result = on_tick(size)
            if asyncio.iscoroutine(result):
                result = await result
            if result is False:
                raise FetchError("fetch was cancelled")

    watcher = asyncio.create_task(watch())
    try:
        done, _ = await asyncio.wait(
            {asyncio.create_task(process.wait()), watcher},
            timeout=timeout_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if watcher in done:
            await watcher
        if not done:
            raise FetchError("download timed out")
        stderr = (await process.stderr.read()).decode(errors="replace") if process.stderr else ""
        if process.returncode != 0:
            raise FetchError(f"downloader exit {process.returncode}: {stderr.strip()[-300:]}")
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await watcher


async def verify_download(part_path: Path, expected_sha256: str | None) -> tuple[int, str, str]:
    size, digest = await asyncio.to_thread(hash_file, part_path)
    if expected_sha256 and digest != expected_sha256:
        raise InvalidImage(f"sha256 mismatch: expected {expected_sha256}, got {digest}")
    return size, digest, "EXPECTED" if expected_sha256 else "COMPUTED"
