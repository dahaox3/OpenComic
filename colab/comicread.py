"""Download a chapter with the pinned ComicReadScript browser adapters."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import io
import ipaddress
import json
from pathlib import Path
import re
import socket
import time
from urllib.parse import urljoin, urlsplit
from uuid import uuid4
import zipfile

import requests
from PIL import Image
from playwright.sync_api import Error as PlaywrightError, sync_playwright


# ComicReadScript by hymbz and contributors, AGPL-3.0-or-later.
SCRIPT_REVISION = '86ea12dcf99fb55b5f4abea7d018de97f5706ed7'
SCRIPT_URL = f'https://raw.githubusercontent.com/dahaox3/ComicReadScript/{SCRIPT_REVISION}/ComicRead.user.js'
SCRIPT_SHA256 = 'c8aade3881afa199dc89bc341a12fe1935b88d8cddfbb10cf590ff51dd76d466'
IMAGE_SUFFIXES = {
    'AVIF': 'avif', 'BMP': 'bmp', 'GIF': 'gif', 'JPEG': 'jpg',
    'PNG': 'png', 'TIFF': 'tiff', 'WEBP': 'webp',
}


def cache_download(path, urls, digest=None):
    if path.is_file():
        content = path.read_bytes()
        if digest is None or hashlib.sha256(content).hexdigest() == digest:
            return content.decode('utf-8')
    for url in urls:
        try:
            response = requests.get(url, timeout=(8, 25))
            response.raise_for_status()
        except requests.RequestException as exc:
            last_error = exc
            continue
        content = response.content
        if digest and hashlib.sha256(content).hexdigest() != digest:
            raise RuntimeError('ComicReadScript 校验失败。')
        source = content.decode('utf-8')
        partial = path.with_name(f'.{path.name}-{uuid4().hex}.part')
        try:
            partial.write_bytes(content)
            partial.replace(path)
        finally:
            partial.unlink(missing_ok=True)
        return source
    raise RuntimeError('ComicReadScript 依赖下载失败，请重试。') from last_error


def script_payload(cache, transport_name, bridge_name):
    folder = cache / SCRIPT_REVISION
    folder.mkdir(parents=True, exist_ok=True)
    script = cache_download(folder / 'ComicRead.user.js', [SCRIPT_URL], SCRIPT_SHA256)
    metadata, script = script.split('// ==/UserScript==', 1)
    version = re.search(r'^// @version\s+(\S+)', metadata, re.M)[1]
    resources = re.findall(r'^// @resource\s+([\w|_-]+)\s+(https://\S+)', metadata, re.M)

    def load_resource(item):
        name, url = item
        urls = [url]
        mirror = re.fullmatch(r'https://registry\.npmmirror\.com/(.+)/([^/]+)/files/(.+)', url)
        if mirror:
            package, release, filename = mirror.groups()
            urls.insert(0, f'https://cdn.jsdelivr.net/npm/{package}@{release}/{filename}')
        return name, cache_download(folder / (name.replace('|', '_') + '.js'), urls)

    with ThreadPoolExecutor(max_workers=6) as pool:
        libraries = dict(pool.map(load_resource, resources))
    # The runtime collects the same page list as the reader, including lazy pages.
    replacements = {
        'return coreCtx;': f'window[{json.dumps(bridge_name)}].collectContext(coreCtx); return coreCtx;',
        'state.manga.onWaitUrlImgs = (imgs) => queue.set(...imgs);':
            'for (let page = 0; page < imgNum; page++) queue.add(page);',
    }
    for original, replacement in replacements.items():
        if script.count(original) != 1:
            raise RuntimeError('ComicReadScript 的读取接口已变更。')
        script = script.replace(original, replacement)
    bridge = Path(__file__).with_name('comicread-bridge.js').read_text(encoding='utf-8')
    bridge = (bridge.replace('OPENCOMIC_TRANSPORT', json.dumps(transport_name))
                    .replace('OPENCOMIC_VERSION', json.dumps(version))
                    .replace('OPENCOMIC_RESOURCES', json.dumps(libraries, ensure_ascii=True)))
    expose = f'window[{json.dumps(bridge_name)}] = {{collectContext, pageList, readImage}};'
    return f'() => {{\n{bridge}\n{expose}\n{script}\n}}'


@lru_cache(maxsize=256)
def public_host(host):
    try:
        addresses = {ipaddress.ip_address(info[4][0]) for info in
                     socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
    except OSError:
        return False
    return bool(addresses) and all(address.is_global and not address.is_multicast for address in addresses)


def public_url(url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in {'http', 'https'} and parsed.hostname and
                parsed.username is None and public_host(parsed.hostname))
    except ValueError:
        return False


def network_reply(session, parameters):
    url = parameters['url']
    method = parameters['method'].upper()
    if method not in {'GET', 'HEAD', 'POST'}:
        raise ValueError('章节读取只使用 GET、HEAD 和 POST。')
    headers = {key: str(value) for key, value in parameters['headers'].items()
               if key.lower() not in {'host', 'cookie', 'content-length', 'connection', 'proxy-authorization'}}
    data = parameters.get('data')
    timeout = min(max((parameters.get('timeout') or 30000)/1000, 1), 45)
    for _ in range(8):
        if not public_url(url):
            raise ValueError('章节资源需要 Colab 可访问的公开网址。')
        with session.request(method, url, headers=headers, data=data, timeout=(8, timeout),
                             allow_redirects=False) as response:
            location = response.headers.get('location')
            if response.status_code in {301, 302, 303, 307, 308} and location:
                target = urljoin(url, location)
                if urlsplit(target).netloc != urlsplit(url).netloc:
                    headers = {k: v for k, v in headers.items() if k.lower() != 'authorization'}
                if response.status_code == 303 or (response.status_code in {301, 302} and method == 'POST'):
                    method, data = 'GET', None
                url = target
                continue
            return {
                'status': response.status_code, 'statusText': response.reason,
                'finalUrl': response.url, 'mime': response.headers.get('content-type', ''),
                'headers': '\r\n'.join(f'{k}: {v}' for k, v in response.headers.items()),
                'body': base64.b64encode(response.content).decode('ascii'),
            }
    raise RuntimeError('章节资源重定向次数过多。')


def wait_for_chapter(page, bridge_name):
    deadline = time.monotonic() + 75
    previous = None
    while time.monotonic() < deadline:
        current = page.evaluate('(name) => window[name]?.pageList()', bridge_name)
        if current is not None and current['images'] == previous:
            return current
        previous = current['images'] if current else None
        page.wait_for_timeout(1700)
    raise RuntimeError('ComicReadScript 未读到完整页序。请填入章节阅读页链接。若网页需要登录，可在已登录的浏览器中用脚本下载 ZIP，再上传到②。')


@contextmanager
def open_chapter(url, cache, executable=None):
    if not public_url(url):
        raise ValueError('请输入 Colab 可访问的公开漫画章节链接。')
    transport = f'__opencomicFetch_{uuid4().hex}'
    bridge = f'__opencomicReader_{uuid4().hex}'
    payload = script_payload(cache, transport, bridge)
    with sync_playwright() as playwright, requests.Session() as session:
        browser = playwright.chromium.launch(executable_path=executable)
        try:
            context = browser.new_context(bypass_csp=True, service_workers='block',
                                          locale='en-US', viewport={'width': 1280, 'height': 800})
            context.route('**/*', lambda route: route.continue_()
                          if public_url(route.request.url) else route.abort())
            page = context.new_page()
            response = page.goto(url, wait_until='domcontentloaded', timeout=45000)
            if response is None or not response.ok or not public_url(page.url):
                status = response.status if response is not None else '无响应'
                raise RuntimeError(f'Colab 无法打开章节网页（{status}）。')

            def fetch_for_reader(src, parameters):
                if src['frame'] != page.main_frame:
                    raise ValueError('仅主阅读页可以下载章节资源。')
                return network_reply(session, parameters)

            page.expose_binding(transport, fetch_for_reader)
            page.evaluate(payload)
            chapter = wait_for_chapter(page, bridge)
            images = chapter['images']

            def read_page(page_number):
                if not 1 <= page_number <= len(images):
                    raise ValueError('页序超出当前章节范围。')
                try:
                    encoded = page.evaluate('([name, src]) => window[name].readImage(src)',
                                            [bridge, images[page_number - 1]])
                    data = base64.b64decode(encoded, validate=True)
                    with Image.open(io.BytesIO(data)) as image:
                        suffix = IMAGE_SUFFIXES[image.format]
                except (OSError, ValueError, KeyError, PlaywrightError) as exc:
                    raise RuntimeError(f'第 {page_number} 页下载失败。') from exc
                return data, suffix

            yield {'title': chapter['title'], 'pages': len(images)}, read_page
        finally:
            browser.close()


def download_chapter(url, destination, cache, executable=None):
    with open_chapter(url, cache, executable) as (chapter, read_page):
        with zipfile.ZipFile(destination, 'w', allowZip64=True) as archive:
            for page_number in range(1, chapter['pages'] + 1):
                data, suffix = read_page(page_number)
                archive.writestr(f'{page_number:04}.{suffix}', data)
        return chapter


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('url')
    parser.add_argument('destination', type=Path)
    parser.add_argument('cache', type=Path)
    parser.add_argument('--chromium')
    args = parser.parse_args()
    try:
        print(json.dumps(download_chapter(args.url, args.destination, args.cache, args.chromium)))
    except PlaywrightError as error:
        parser.exit(1, f'章节浏览器加载失败：{str(error).splitlines()[0]}\n')
    except (RuntimeError, ValueError, OSError) as error:
        parser.exit(1, str(error) + '\n')
