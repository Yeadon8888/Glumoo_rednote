"""Cangyuan IMAGE jobs. Persist accepted IDs before polling so retries can resume."""
import base64
import hashlib
import json
import re
import time
import uuid
from pathlib import Path

import requests
from filelock import FileLock, Timeout

from backend.utils.image_compressor import compress_image, image_mime

BASE = "https://direct-api.cangyuansuanli.cn"


def _field(data, *names):
    if isinstance(data, dict):
        for name in names:
            value = data.get(name)
            if isinstance(value, str) and value:
                return value
        for key in ("data", "result", "results", "output", "images", "response", "task"):
            value = _field(data.get(key), *names)
            if value:
                return value
    elif isinstance(data, list):
        for item in data:
            value = _field(item, *names)
            if value:
                return value
    return None


def _read(response):
    if response.status_code not in (200, 201, 202):
        raise RuntimeError(f"沧元图片服务请求失败，HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError:
        raise RuntimeError("沧元图片服务响应格式异常") from None


def _record(path, job_id, status):
    temp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    temp.write_text(json.dumps({"task_id": job_id, "status": status}), encoding="utf-8")
    temp.replace(path)


def generate(client, prompt, aspect, model, references, job_dir, trace):
    if client.base_url != BASE or model != "gpt-image-2.6-sunburst-2k":
        raise ValueError("请检查沧元图片服务配置")
    if len(references) > 16:
        raise ValueError("沧元生图最多支持 16 张参考图，请减少参考图或产品图。")

    endpoint = "edits" if references else "generations"
    url = f"{BASE}/v1/images/{endpoint}"
    headers = {"Authorization": f"Bearer {client.api_key}", "Accept": "application/json"}
    fields = {"model": model, "prompt": prompt, "quality": client.quality, "size": aspect,
              "n": 1, "async": True}
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode())
    for image in references:
        digest.update(hashlib.sha256(image).digest())
    folder = Path(job_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (digest.hexdigest() + ".json")
    try:
        with FileLock(str(path) + ".lock", timeout=0):
            return _run(client, references, fields, path, trace, url, headers)
    except Timeout:
        raise RuntimeError("此页正在生成，请等待原任务完成。") from None


def _run(client, references, fields, path, trace, url, headers):
    previous = json.loads(path.read_text()) if path.exists() else {}
    job_id = previous.get("task_id") if previous.get("status") == "pending" else None
    result = {}
    if not job_id:
        if references:
            files = []
            for i, image in enumerate(references):
                raw = compress_image(image, max_size_kb=1500)
                files.append(("image[]", (f"ref-{i}.{client._image_extension(raw)}", raw, image_mime(raw))))
            body = {"data": {**fields, "async": "true", "n": "1"}, "files": files}
        else:
            body = {"json": fields}
        result = _read(requests.post(url, headers=headers, timeout=(10, 180),
                                     allow_redirects=False, **body))
        job_id = _field(result, "task_id") or _field(result, "id")
    if job_id:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", job_id) or job_id in {".", ".."}:
            raise RuntimeError("沧元任务编号格式异常")
        _record(path, job_id, "pending")
        if trace is not None:
            trace["upstream_task_id"] = job_id

    deadline = time.monotonic() + 900
    while True:
        status = (_field(result, "status", "state") or "").lower()
        if status in {"failed", "failure", "error", "cancelled", "canceled", "rejected", "expired"}:
            if job_id:
                _record(path, job_id, "failed")
            raise RuntimeError("沧元生图任务失败，请检查沧元任务日志。")
        b64 = _field(result, "b64_json")
        picture = base64.b64decode(b64.split(",", 1)[-1]) if b64 else None
        if not picture and status not in {"queued", "pending", "running", "processing", "in_progress"}:
            link = _field(result, "url", "image_url", "output_url", "result_url")
            if link and link.startswith("https://"):
                picture = client._download_image(link)
            elif link and link.startswith("data:image"):
                picture = base64.b64decode(link.split(",", 1)[1])
        if picture:
            if job_id:
                _record(path, job_id, "done")
            return picture
        if not job_id:
            raise RuntimeError("沧元没有返回图片或任务编号。")
        if time.monotonic() >= deadline:
            raise RuntimeError("沧元仍未返回图片，重试本页可继续查询原任务。")
        time.sleep(6)
        try:
            response = requests.get(f"{url}/{job_id}", headers=headers, timeout=(10, 45),
                                    allow_redirects=False)
        except (requests.Timeout, requests.ConnectionError):
            continue
        if response.status_code in (429, 500, 502, 503, 504):
            continue
        if response.status_code in (404, 410):
            _record(path, job_id, "expired")
            raise RuntimeError("沧元未找到原任务，请核对任务日志后重新生成。")
        result = _read(response)
