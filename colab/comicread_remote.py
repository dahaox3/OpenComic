"""Claim chapter-page requests from the relay and reuse one warm OpenComic worker."""

import base64
from collections import OrderedDict
from contextlib import contextmanager
import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image, ImageDraw
import requests

from comicread import network_reply, open_chapter, public_url


class RelayError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Relay:
    def __init__(self, url, token):
        if not re.fullmatch(r'https://script\.google\.com/macros/s/[\w-]+/exec', url):
            raise ValueError('请填写 Apps Script 部署后的 /exec 地址。')
        if len(token) < 32:
            raise ValueError('请填写 COMICREAD_WORKER_TOKEN。')
        self.url = url
        self.token = token
        self.session = requests.Session()

    def call(self, action, **fields):
        try:
            response = self.session.post(self.url, json=dict(action=action, token=self.token, **fields),
                                         timeout=(8, 25), allow_redirects=False)
            if response.is_redirect:
                target = urlsplit(response.headers['Location'])
                if target.scheme != 'https' or target.netloc != 'script.googleusercontent.com':
                    raise RelayError(401, '请确认 Web 应用以部署者身份运行，并允许任何人访问。')
                response = self.session.get(target.geturl(), timeout=(8, 25), allow_redirects=False)
            if response.status_code in (401, 403, 404):
                raise RelayError(response.status_code, '接力服务不可访问，请检查 /exec 地址及部署设置。')
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError, KeyError) as exc:
            raise RelayError(503, '接力网络暂时不可用。') from exc
        if not isinstance(payload, dict) or not isinstance(payload.get('status'), int):
            raise RelayError(503, '接力服务返回了无效响应。')
        if payload['status'] != 200:
            raise RelayError(payload['status'], payload.get('data', {}).get('error', '接力请求失败。'))
        return payload['data']

    def call_with_retry(self, action, *, seconds=45, **fields):
        deadline = monotonic() + seconds
        interval = 1
        while True:
            try:
                return self.call(action, **fields)
            except RelayError as exc:
                if exc.status not in (429, 503) or monotonic() + interval >= deadline:
                    raise
                sleep(interval)
                interval = min(interval * 2, 8)


@contextmanager
def job_lease(relay, fields, cancelled):
    stop = Event()

    def renew():
        heartbeat = Relay(relay.url, relay.token)
        try:
            while not stop.wait(1):
                try:
                    heartbeat.call('heartbeat', **fields)
                except RelayError as exc:
                    if exc.status == 409:
                        if not stop.is_set():
                            try:
                                cancelled.touch()
                            except FileNotFoundError:
                                pass
                        return
        finally:
            heartbeat.session.close()

    thread = Thread(target=renew, name='comicread-lease', daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1)


@contextmanager
def chapter_reader(link, expected_pages, cache, chapter_source, chapter_pages):
    if not public_url(link):
        raise ValueError('需要 Colab 可直接访问的公开章节阅读页。')
    if chapter_source(link):
        try:
            _, urls, headers = chapter_pages(link)
        except (ValueError, requests.RequestException):
            urls = []
        if len(urls) == expected_pages:
            with requests.Session() as session:
                def read_copy_page(number):
                    response = network_reply(session, dict(url=urls[number - 1], method='GET',
                                                          headers=headers, timeout=25000))
                    if response['status'] != 200:
                        raise ValueError(f'第 {number} 页原图返回 HTTP {response["status"]}。')
                    return base64.b64decode(response['body'], validate=True)
                yield read_copy_page
            return
    with open_chapter(link, cache) as (chapter, read_page):
        if chapter['pages'] != expected_pages:
            raise ValueError(f'手机目录有 {expected_pages} 页，Colab 读取到 {chapter["pages"]} 页，无法匹配页序。')
        yield lambda number: read_page(number)[0]


class ChapterPages:
    def __init__(self, cache, chapter_source, chapter_pages):
        self.cache = cache
        self.chapter_source = chapter_source
        self.chapter_pages = chapter_pages
        self.key = None
        self.context = None
        self.read_page = None

    def close(self):
        if self.context is not None:
            try:
                self.context.__exit__(None, None, None)
            finally:
                self.context = self.read_page = self.key = None

    def read(self, job):
        count, index = job['pageCount'], job['page']
        if not 1 <= index <= count:
            raise ValueError('页序超出章节范围。')
        key = job['chapter'], count
        if key != self.key:
            self.close()
            context = chapter_reader(*key, self.cache, self.chapter_source, self.chapter_pages)
            self.read_page = context.__enter__()
            self.context, self.key = context, key
        return self.read_page(index)


def configure_daemon_residency(root):
    """Keep artifact, descreen, halftone mask, and upscale networks resident."""
    path = root / 'worker.cjs'
    base = root / 'worker-base.cjs'
    wrapper = """const AI = require('opencomic-ai-bin');
const fs = require('node:fs');
const path = require('node:path');
AI.setConcurrentDaemons(4);
AI.setDaemonIdleTimeout(24 * 60 * 60 * 1000);
const nativeImage = AI.image;
AI.image = async (...args) => {
  const cancelled = path.join(path.dirname(args[1]), '.comicread-cancelled');
  function check() {
    if (fs.existsSync(cancelled)) throw new Error('ComicRead job cancelled.');
  }
  check();
  const output = await nativeImage(...args);
  check();
  return output;
};
require('./worker-base.cjs');
"""
    source = path.read_text(encoding='utf-8')
    if source != wrapper:
        if "require('./worker-base.cjs');" not in source:
            base.write_text(source, encoding='utf-8')
        path.write_text(wrapper, encoding='utf-8')


def warm_gpu(convert, process, folder):
    image = Image.linear_gradient('L').resize((768, 1024)).convert('RGB')
    draw = ImageDraw.Draw(image)
    for x in range(32, 224, 8):
        for y in range(96, 224, 8):
            draw.ellipse((x, y, x + 3, y + 3), fill=(48, 48, 48))
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    buffer.seek(0)
    result = convert(buffer, folder, process)
    with Image.open(result) as output:
        if output.getextrema()[0][1] < 32:
            raise RuntimeError('GPU 预热返回了异常暗图，未启动接力。')


def image_result(data, folder, convert, process):
    source = io.BytesIO(data)
    with Image.open(source) as image:
        if image.width * image.height > 16_000_000:
            raise ValueError('单页超过 1600 万像素。')
    source.seek(0)
    result = convert(source, folder, process)
    with Image.open(result) as image, io.BytesIO() as buffer:
        image.save(buffer, 'WEBP', lossless=True, method=1)
        if buffer.tell() > 24 * 1024 * 1024:
            raise ValueError('成品单页超过 24 MiB。')
        return base64.b64encode(buffer.getvalue()).decode('ascii')


def report_failure(relay, fields, message):
    try:
        relay.call_with_retry('fail', seconds=18, error=message, **fields)
    except RelayError as exc:
        if exc.status not in (409, 429, 503):
            raise


class PageCache:
    def __init__(self, limit=48 * 1024 * 1024):
        self.pages = OrderedDict()
        self.size = 0
        self.limit = limit
        self.epoch = None

    def sync(self, epoch):
        if self.epoch != epoch:
            self.pages.clear()
            self.size = 0
            self.epoch = epoch

    def get(self, key):
        if key in self.pages:
            self.pages.move_to_end(key)
        return self.pages.get(key)

    def put(self, key, page):
        if len(page) <= self.limit:
            self.size -= len(self.pages.pop(key, ''))
            self.pages[key] = page
            self.size += len(page)
            while self.size > self.limit:
                _, previous = self.pages.popitem(last=False)
                self.size -= len(previous)


def serve_jobs(relay, root, steps, worker, convert, chapter_source, chapter_pages):
    """Own the worker process until stopped, reconnecting to the relay on transient errors."""
    fingerprint = hashlib.sha256(json.dumps(['1.6.4', 'lossless-webp', steps], sort_keys=True).encode()).hexdigest()[:24]
    owner = uuid4().hex
    chapters = ChapterPages(root / 'comicread-assets', chapter_source, chapter_pages)
    cache = PageCache()
    configure_daemon_residency(root)
    announced = False
    try:
        with tempfile.TemporaryDirectory(dir=root, prefix='remote-') as scratch:
            scratch = Path(scratch)
            while True:
                print('正在预热 GPU：去伪影、去网点、掩膜和 2× 超分。', flush=True)
                with worker(steps) as process:
                    warm_gpu(convert, process, scratch)
                    handled_at = 0
                    while True:
                        try:
                            received = relay.call_with_retry('claim', worker=owner, fingerprint=fingerprint)
                            cache.sync(received.get('cacheEpoch', 0))
                            job = received['job']
                        except RelayError as exc:
                            if exc.status not in (429, 503):
                                raise
                            print('接力暂时不可用，GPU 模型继续驻留，正在重连。', flush=True)
                            sleep(6)
                            continue
                        if not announced:
                            print('GPU 已就绪，手机可以测试连接。停止本单元可释放 GPU。', flush=True)
                            announced = True
                        if job is None:
                            sleep(0.65 if monotonic() - handled_at < 20 else 2.5)
                            continue
                        fields = dict(worker=owner, id=job['id'], lease=job['lease'])
                        handled_at = monotonic()
                        key = job['chapter'], job['page'], job['pageCount']
                        cached = cache.get(key)
                        with tempfile.TemporaryDirectory(dir=scratch) as item_folder:
                            item_folder = Path(item_folder)
                            cancelled = item_folder / '.comicread-cancelled'
                            try:
                                with job_lease(relay, fields, cancelled):
                                    encoded = cached
                                    if encoded is None:
                                        try:
                                            data = chapters.read(job)
                                        except Exception as exc:
                                            chapters.close()
                                            if not cancelled.exists():
                                                report_failure(relay, fields, str(exc))
                                            continue
                                        if cancelled.exists():
                                            continue
                                        encoded = image_result(data, item_folder, convert, process)
                                    if cancelled.exists():
                                        continue
                                    if cached is None:
                                        cache.put(key, encoded)
                                    relay.call_with_retry('finish', image=encoded, **fields)
                            except RelayError as exc:
                                if exc.status not in (409, 429, 503):
                                    raise
                                continue
                            except (ValueError, OSError) as exc:
                                if not cancelled.exists():
                                    report_failure(relay, fields, str(exc))
                                continue
                            except RuntimeError as exc:
                                if cancelled.exists():
                                    continue
                                report_failure(relay, fields, str(exc))
                                try:
                                    relay.call('offline', worker=owner)
                                except RelayError:
                                    pass
                                announced = False
                                print('推理进程异常，正在重新加载模型。', flush=True)
                                break
                        method = '缓存回传' if cached is not None else '处理并回传'
                        print(f'第 {job["page"]} 页{method}耗时 {monotonic()-handled_at:.2f} 秒。', flush=True)
    finally:
        try:
            relay.call('offline', worker=owner)
        except RelayError:
            pass
        finally:
            chapters.close()
            relay.session.close()
