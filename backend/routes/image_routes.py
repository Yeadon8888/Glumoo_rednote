"""
图片生成相关 API 路由

包含功能：
- 批量生成图片（SSE 流式返回）
- 获取图片
- 重试/重新生成单张图片
- 批量重试失败图片
- 获取任务状态
"""

import os
import json
import io
import base64
import logging
import shutil
import uuid
from tempfile import NamedTemporaryFile
from pathlib import Path
from PIL import Image, ImageOps
from flask import Blueprint, request, jsonify, Response, send_file
from backend.errors import ensure_app_error
from backend.services.image import get_image_service, dual_service
from .utils import (
    api_error_response,
    log_request,
    log_error,
    normalize_error_result,
    validation_error,
)

logger = logging.getLogger(__name__)


def create_image_blueprint():
    """创建图片路由蓝图（工厂函数，支持多次调用）"""
    image_bp = Blueprint('image', __name__)

    # ==================== 图片生成 ====================

    @image_bp.route('/generate', methods=['POST'])
    def generate_images():
        """
        批量生成图片（SSE 流式返回）

        请求体：
        - pages: 页面列表（必填）
        - task_id: 任务 ID
        - full_outline: 完整大纲文本
        - user_topic: 用户原始输入主题
        - user_images: base64 编码的用户参考图片列表

        返回：
        SSE 事件流，包含以下事件类型：
        - image: 单张图片生成完成
        - error: 生成错误
        - complete: 全部完成
        """
        try:
            data = request.get_json()
            pages = data.get('pages')
            task_id = data.get('task_id')
            record_id = data.get('record_id')
            force = bool(data.get('force', False))
            full_outline = data.get('full_outline', '')
            user_topic = data.get('user_topic', '')
            layout_mimic_mode = bool(data.get('layout_mimic_mode', False))
            platform = data.get('platform', 'xiaohongshu')
            style_id = data.get('style_id', 'general')

            # 解析 base64 格式的用户参考图片
            user_images = _parse_base64_images(data.get('user_images', []))
            product_images = _parse_base64_images(data.get('product_images', []))
            product_names = data.get('product_names', [])

            log_request('/generate', {
                'pages_count': len(pages) if pages else 0,
                'task_id': task_id,
                'record_id': record_id,
                'force': force,
                'user_topic': user_topic[:50] if user_topic else None,
                'user_images': user_images,
                'product_images': product_images,
                'layout_mimic_mode': layout_mimic_mode,
                'platform': platform,
            })

            if not pages:
                logger.warning("图片生成请求缺少 pages 参数")
                return api_error_response(
                    validation_error("pages 不能为空", "请提供要生成的页面列表数据。"),
                    context={"endpoint": "/api/generate", "record_id": record_id},
                )

            from backend.style_profiles import is_glumoo_style
            if is_glumoo_style(style_id):
                ids = next((page["reference_choices"] for page in pages if page.get("reference_choices")), None)
                if ids:
                    user_images = list(dict.fromkeys(user_images))
                if len(user_images) < 6:
                    context = {}
                    if not ids and record_id and Path(record_id).name == record_id:
                        from backend.services.history import get_history_service
                        record = get_history_service().get_record(record_id, sync_images=False) or {}
                        context = (record.get("outline") or {}).get("context") or {}
                    if not ids and context.get("reference_choices"):
                        ids = [item["id"] for item in context["reference_choices"]]
                    if isinstance(ids, list) and len(user_images) + len(ids) == 6:
                        from backend.services.visual_research import reference_bytes
                        user_images.extend(reference_bytes(ids))
                    elif not user_images and not ids and not context.get("sop_version"):
                        # Retain deterministic recovery for records created before reference IDs existed.
                        from backend.services.glumoo_reference_library import select_glumoo_references
                        user_images = select_glumoo_references(user_topic, style_id)
                    if len(user_images) != 6:
                        return api_error_response(
                            validation_error(
                                "本次创作的六张参考图未能完整恢复",
                                "请在创作中心从参考库选图或上传补齐，合计 6 张后再生成。"
                            ),
                            context={"endpoint": "/api/generate", "record_id": record_id},
                        )
                    logger.info("Glumoo 生图阶段已自动复用主题对应的 6 张参考图")
                elif len(user_images) != 6:
                    return api_error_response(
                        validation_error(
                            "画面参考图合计需要 6 张",
                            f"当前收到 {len(user_images)} 张。请在创作中心调整库内选图或上传图，合计 6 张后再生成。"
                        ),
                        context={"endpoint": "/api/generate", "record_id": record_id},
                    )
                from backend.services.visual_research import bind_references
                bind_references(pages, ids or [], user_topic, style_id)
                if not product_images:
                    return api_error_response(
                        validation_error(
                            "Glumoo SOP 缺少独立产品资产",
                            "请从品牌素材库选择本套实际出现的正式产品图。"
                        ),
                        context={"endpoint": "/api/generate", "record_id": record_id},
                    )
                if len(product_names) != len(product_images):
                    return api_error_response(
                        validation_error(
                            "产品清单与产品图片不一致",
                            "请回到首页重新选择本次产品后生成大纲。"
                        ),
                        context={"endpoint": "/api/generate", "record_id": record_id},
                    )
                from backend.services.glumoo_product_scope import find_scope_conflict
                conflict = find_scope_conflict(product_names, pages)
                if conflict:
                    return api_error_response(validation_error("大纲产品范围与所选产品不一致", conflict), context={"endpoint": "/api/generate"})

            logger.info(f"🖼️  开始图片生成任务: {task_id}, 共 {len(pages)} 页")
            lock = None
            if platform == "dual":
                from backend.services.dual import prepare_job, stream_job
                from filelock import FileLock, Timeout
                try:
                    record_id = str(uuid.UUID(str(record_id)))
                    task_id = "task_dual_" + record_id
                    image_service = dual_service(task_id)
                    lock = FileLock(str(Path(image_service.history_root_dir) / f".{task_id}.lock"),
                                    thread_local=False)
                    lock.acquire(timeout=0)
                    prepare_job(image_service.history_service, record_id, pages, product_names, style_id)
                    force = False
                except Timeout:
                    return api_error_response("该套装正在生成，请稍后从历史记录查看。", status=409)
                except Exception as exc:
                    if lock:
                        lock.release()
                    if isinstance(exc, ValueError):
                        return api_error_response(validation_error(str(exc)))
                    logger.warning("双语稿准备失败: %s", type(exc).__name__)
                    return api_error_response("双语稿生成失败，请返回大纲重试。尚未提交图片。", status=502)
            else:
                image_service = get_image_service()

            def generate():
                """SSE 事件生成器"""
                for event in image_service.generate_images(
                    pages, task_id, full_outline,
                    user_images=user_images if user_images else None,
                    user_topic=user_topic,
                    record_id=record_id,
                    force=force,
                    layout_mimic_mode=layout_mimic_mode,
                    platform=platform,
                    style_id=style_id,
                    product_images=product_images if product_images else None,
                    product_names=product_names,
                ):
                    event_type = event["event"]
                    event_data = _normalize_sse_error(
                        event_type,
                        event["data"],
                        {
                            "endpoint": "/api/generate",
                            "task_id": task_id,
                            "record_id": record_id,
                        },
                    )

                    # 格式化为 SSE 格式
                    yield f"event: {event_type}\n"
                    yield f"data: {json.dumps(event_data, ensure_ascii=False)}\n\n"

            return Response(
                stream_job(generate, lock) if lock else generate(),
                mimetype='text/event-stream',
                headers={
                    'Cache-Control': 'no-cache',
                    'X-Accel-Buffering': 'no',
                }
            )

        except Exception as e:
            log_error('/generate', e)
            return api_error_response(e, context={"endpoint": "/api/generate"})

    # ==================== 图片获取 ====================

    @image_bp.route('/images/<task_id>/<filename>', methods=['GET'])
    def get_image(task_id, filename):
        """
        获取图片文件

        路径参数：
        - task_id: 任务 ID
        - filename: 文件名

        查询参数：
        - thumbnail: 是否返回缩略图（默认 true）

        返回：
        - 成功：图片文件
        - 失败：JSON 错误信息
        """
        try:
            logger.debug(f"获取图片: {task_id}/{filename}")

            from pathlib import Path
            if task_id in (".", "..") or Path(filename).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                return jsonify({"error": "图片不存在"}), 404

            # 检查是否请求缩略图
            thumbnail = request.args.get('thumbnail', 'true').lower() == 'true'

            # 构建 history 目录路径
            from backend.services.history import get_history_service
            history_root = get_history_service().history_dir
            if request.args.get("platform") == "instagram":
                task_id = os.path.join(task_id, "instagram")

            if thumbnail:
                # 尝试返回缩略图
                thumb_filename = f"thumb_{filename}"
                thumb_filepath = os.path.join(history_root, task_id, thumb_filename)

                if os.path.exists(thumb_filepath):
                    return send_file(thumb_filepath, mimetype='image/png')

            # 返回原图
            filepath = os.path.join(history_root, task_id, filename)

            if not os.path.exists(filepath):
                return api_error_response(
                    "图片不存在",
                    status=404,
                    context={"endpoint": "/api/images", "task_id": task_id, "filename": filename},
                )

            return send_file(filepath, mimetype='image/png')

        except Exception as e:
            log_error('/images', e)
            return api_error_response(e, context={"endpoint": "/api/images", "task_id": task_id, "filename": filename})

    # ==================== 重试和重新生成 ====================

    @image_bp.route('/retry', methods=['POST'])
    def retry_single_image():
        """
        重试生成单张失败的图片

        请求体：
        - task_id: 任务 ID（必填）
        - page: 页面信息（必填）
        - use_reference: 是否使用参考图（默认 true）

        返回：
        - success: 是否成功
        - image_url: 新图片 URL
        """
        try:
            data = request.get_json()
            task_id = data.get('task_id')
            page = data.get('page')
            use_reference = data.get('use_reference', True)
            record_id = data.get('record_id')

            log_request('/retry', {
                'task_id': task_id,
                'record_id': record_id,
                'page_index': page.get('index') if page else None
            })

            if not task_id or not page:
                logger.warning("重试请求缺少必要参数")
                return api_error_response(
                    validation_error("task_id 和 page 不能为空", "请提供任务 ID 和页面信息。"),
                    context={"endpoint": "/api/retry", "task_id": task_id, "record_id": record_id},
                )

            logger.info(f"🔄 重试生成图片: task={task_id}, page={page.get('index')}")
            image_service = dual_service(task_id) if str(task_id).startswith("task_dual_") else get_image_service()
            result = image_service.retry_single_image(
                task_id,
                page,
                use_reference,
                record_id=record_id,
            )

            if result["success"]:
                logger.info(f"✅ 图片重试成功: {result.get('image_url')}")
            else:
                logger.error(f"❌ 图片重试失败: {result.get('error')}")
                result = normalize_error_result(
                    result,
                    context={"endpoint": "/api/retry", "task_id": task_id, "record_id": record_id},
                    fallback_status=500,
                )

            return jsonify(result), 200 if result["success"] else result["error"].get("status", 500)

        except Exception as e:
            log_error('/retry', e)
            return api_error_response(e, context={"endpoint": "/api/retry"})

    @image_bp.route('/retry-failed', methods=['POST'])
    def retry_failed_images():
        """
        批量重试失败的图片（SSE 流式返回）

        请求体：
        - task_id: 任务 ID（必填）
        - pages: 要重试的页面列表（必填）

        返回：
        SSE 事件流
        """
        try:
            data = request.get_json()
            task_id = data.get('task_id')
            pages = data.get('pages')
            record_id = data.get('record_id')

            log_request('/retry-failed', {
                'task_id': task_id,
                'record_id': record_id,
                'pages_count': len(pages) if pages else 0
            })

            if not task_id or not pages:
                logger.warning("批量重试请求缺少必要参数")
                return api_error_response(
                    validation_error("task_id 和 pages 不能为空", "请提供任务 ID 和要重试的页面列表。"),
                    context={"endpoint": "/api/retry-failed", "task_id": task_id, "record_id": record_id},
                )

            logger.info(f"🔄 批量重试失败图片: task={task_id}, 共 {len(pages)} 页")
            image_service = dual_service(task_id) if str(task_id).startswith("task_dual_") else get_image_service()

            def generate():
                """SSE 事件生成器"""
                for event in image_service.retry_failed_images(task_id, pages, record_id=record_id):
                    event_type = event["event"]
                    event_data = _normalize_sse_error(
                        event_type,
                        event["data"],
                        {
                            "endpoint": "/api/retry-failed",
                            "task_id": task_id,
                            "record_id": record_id,
                        },
                    )

                    yield f"event: {event_type}\n"
                    yield f"data: {json.dumps(event_data, ensure_ascii=False)}\n\n"

            return Response(
                generate(),
                mimetype='text/event-stream',
                headers={
                    'Cache-Control': 'no-cache',
                    'X-Accel-Buffering': 'no',
                }
            )

        except Exception as e:
            log_error('/retry-failed', e)
            return api_error_response(e, context={"endpoint": "/api/retry-failed"})

    @image_bp.route('/regenerate', methods=['POST'])
    def regenerate_image():
        """
        重新生成图片（即使成功的也可以重新生成）

        请求体：
        - task_id: 任务 ID（必填）
        - page: 页面信息（必填）
        - use_reference: 是否使用参考图（默认 true）
        - full_outline: 完整大纲文本（用于上下文）
        - user_topic: 用户原始输入主题

        返回：
        - success: 是否成功
        - image_url: 新图片 URL
        """
        try:
            data = request.get_json()
            task_id = data.get('task_id')
            page = data.get('page')
            use_reference = data.get('use_reference', True)
            full_outline = data.get('full_outline', '')
            user_topic = data.get('user_topic', '')
            record_id = data.get('record_id')

            log_request('/regenerate', {
                'task_id': task_id,
                'record_id': record_id,
                'page_index': page.get('index') if page else None
            })

            if not task_id or not page:
                logger.warning("重新生成请求缺少必要参数")
                return api_error_response(
                    validation_error("task_id 和 page 不能为空", "请提供任务 ID 和页面信息。"),
                    context={"endpoint": "/api/regenerate", "task_id": task_id, "record_id": record_id},
                )

            logger.info(f"🔄 重新生成图片: task={task_id}, page={page.get('index')}")
            image_service = dual_service(task_id) if str(task_id).startswith("task_dual_") else get_image_service()
            result = image_service.regenerate_image(
                task_id, page, use_reference,
                full_outline=full_outline,
                user_topic=user_topic,
                record_id=record_id
            )

            if result["success"]:
                logger.info(f"✅ 图片重新生成成功: {result.get('image_url')}")
            else:
                logger.error(f"❌ 图片重新生成失败: {result.get('error')}")
                result = normalize_error_result(
                    result,
                    context={"endpoint": "/api/regenerate", "task_id": task_id, "record_id": record_id},
                    fallback_status=500,
                )

            return jsonify(result), 200 if result["success"] else result["error"].get("status", 500)

        except Exception as e:
            log_error('/regenerate', e)
            return api_error_response(e, context={"endpoint": "/api/regenerate"})

    # ==================== 任务状态 ====================

    @image_bp.route('/task/<task_id>', methods=['GET'])
    def get_task_state(task_id):
        """
        获取任务状态

        路径参数：
        - task_id: 任务 ID

        返回：
        - success: 是否成功
        - state: 任务状态
          - generated: 已生成的图片
          - failed: 失败的图片
          - has_cover: 是否有封面图
        """
        try:
            image_service = dual_service(task_id) if task_id.startswith("task_dual_") else get_image_service()
            state = image_service.get_task_state(task_id)

            if state is None:
                return api_error_response(
                    f"任务不存在：{task_id}",
                    status=404,
                    context={"endpoint": "/api/task", "task_id": task_id},
                )

            # 不返回封面图片数据（太大）
            safe_state = {
                "generated": state.get("generated", {}),
                "failed": state.get("failed", {}),
                "has_cover": state.get("cover_image") is not None
            }

            return jsonify({
                "success": True,
                "state": safe_state
            }), 200

        except Exception as e:
            return api_error_response(e, context={"endpoint": "/api/task", "task_id": task_id})

    # ==================== 健康检查 ====================

    @image_bp.route('/brand-assets', methods=['GET', 'POST'])
    def brand_assets():
        """持久化品牌参考图，供多次创作复用。"""
        asset_dir = _brand_asset_dir()
        if request.method == 'POST':
            files = request.files.getlist('images')
            if not files:
                return api_error_response(
                    validation_error("images 不能为空", "请选择要保存的品牌素材。"),
                    context={"endpoint": "/api/brand-assets"},
                )

            if len(files) > 24:
                return api_error_response(validation_error("图片数量过多", "单次最多收藏 24 张。"))
            uploads = []
            for upload in files:
                try:
                    with Image.open(upload.stream) as image:
                        suffix = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}.get(image.format)
                        if suffix is None:
                            raise ValueError("unsupported format")
                        image.verify()
                    upload.stream.seek(0)
                except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
                    return api_error_response(validation_error("图片无法读取", "请选择有效的 PNG、JPEG 或 WebP 图片。"))
                uploads.append((upload, suffix))

            saved = []
            for upload, suffix in uploads:
                path = asset_dir / f"asset_{uuid.uuid4().hex[:12]}{suffix}"
                with NamedTemporaryFile(dir=asset_dir, delete=False) as staging:
                    try:
                        upload.save(staging)
                        staging.close()
                        os.replace(staging.name, path)
                    finally:
                        Path(staging.name).unlink(missing_ok=True)
                saved.append(_brand_asset_payload(path))
            return jsonify({"success": True, "assets": saved}), 201

        assets = [
            _brand_asset_payload(path)
            for path in sorted(asset_dir.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True)
            if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
        ]
        return jsonify({"success": True, "assets": assets}), 200

    @image_bp.route('/brand-assets/<filename>', methods=['GET', 'DELETE'])
    def brand_asset_file(filename: str):
        asset_dir = _brand_asset_dir()
        safe_name = os.path.basename(filename)
        asset_path = asset_dir / safe_name
        if safe_name != filename or not asset_path.is_file():
            return api_error_response("Brand asset not found", status=404)
        if request.method == 'DELETE':
            asset_path.unlink()
            return jsonify({"success": True}), 200
        if request.args.get("preview") == "1":
            return _brand_asset_preview(asset_path)
        return send_file(asset_path)

    # ==================== 健康检查 ====================

    @image_bp.route('/health', methods=['GET'])
    def health_check():
        """
        健康检查接口

        返回：
        - success: 服务是否正常
        - message: 状态消息
        """
        history_root = os.getenv(
            "HISTORY_DIR",
            os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "history"),
        )
        try:
            os.makedirs(history_root, exist_ok=True)
            storage = shutil.disk_usage(history_root)
            storage_writable = os.access(history_root, os.W_OK)
        except OSError as error:
            logger.error("健康检查无法访问历史目录: %s", error)
            return jsonify({
                "success": False,
                "status": "unhealthy",
                "checks": {"storage": "unavailable"},
            }), 503

        status = "healthy" if storage_writable else "unhealthy"
        return jsonify({
            "success": storage_writable,
            "status": status,
            "version": "1.4.3-glumoo",
            "checks": {
                "api": "ok",
                "storage": "ok" if storage_writable else "read_only",
                "storage_free_mb": round(storage.free / 1024 / 1024),
            },
        }), 200 if storage_writable else 503

    return image_bp


# ==================== 辅助函数 ====================

def _brand_asset_dir() -> Path:
    history_root = Path(os.getenv(
        "HISTORY_DIR",
        Path(__file__).resolve().parents[2] / "history",
    ))
    asset_dir = history_root / "brand_assets"
    asset_dir.mkdir(parents=True, exist_ok=True)
    return asset_dir


def _brand_asset_preview(path: Path):
    stat = path.stat()
    tag = f"brand-preview-v1-{path.name}-{stat.st_mtime_ns}-{stat.st_size}"
    if request.if_none_match.contains(tag):
        response = Response(status=304)
        response.set_etag(tag)
    else:
        with Image.open(path) as image:
            image.thumbnail((320, 320), Image.Resampling.LANCZOS)
            thumbnail = ImageOps.exif_transpose(image).convert("RGBA")
            background = Image.new("RGB", thumbnail.size, "white")
            background.paste(thumbnail, mask=thumbnail.getchannel("A"))
            output = io.BytesIO()
            background.save(output, "JPEG", quality=84)
        output.seek(0)
        response = send_file(output, mimetype="image/jpeg", etag=tag)
    response.cache_control.private = True
    return response


def _brand_asset_payload(path: Path) -> dict:
    return {
        "filename": path.name,
        "url": f"/api/brand-assets/{path.name}",
        "size": path.stat().st_size,
        "updated_at": path.stat().st_mtime,
    }

def _parse_base64_images(images_base64: list) -> list:
    """
    解析 base64 编码的图片列表

    Args:
        images_base64: base64 编码的图片字符串列表

    Returns:
        list: 解码后的图片二进制数据列表
    """
    if not images_base64:
        return []

    images = []
    for img_b64 in images_base64:
        # 移除可能的 data URL 前缀（如 data:image/png;base64,）
        if ',' in img_b64:
            img_b64 = img_b64.split(',')[1]
        images.append(base64.b64decode(img_b64))

    return images


def _normalize_sse_error(event_type: str, data: dict, context: dict) -> dict:
    if event_type != "error":
        return data

    next_data = dict(data)
    if isinstance(next_data.get("error"), dict):
        return next_data

    app_error = ensure_app_error(
        next_data.get("error") or next_data.get("message") or "图片生成失败",
        context=context,
    )
    next_data["error"] = app_error.to_dict()
    next_data["message"] = app_error.to_message()
    next_data["retryable"] = bool(next_data.get("retryable", app_error.retryable))
    return next_data
