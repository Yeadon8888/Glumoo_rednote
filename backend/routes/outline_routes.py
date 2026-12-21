"""
大纲生成相关 API 路由

包含功能：
- 生成大纲（支持图片上传）
"""

import time
import base64
import logging
import json
from flask import Blueprint, request, jsonify
from backend.services.outline import get_outline_service
from .utils import (
    api_error_response,
    log_request,
    log_error,
    normalize_error_result,
    normalize_text_provider_failure,
    validation_error,
)

logger = logging.getLogger(__name__)


def create_outline_blueprint():
    """创建大纲路由蓝图（工厂函数，支持多次调用）"""
    outline_bp = Blueprint('outline', __name__)

    @outline_bp.route('/outline', methods=['POST'])
    def generate_outline():
        """
        生成大纲（支持图片上传）

        请求格式：
        1. multipart/form-data（带图片文件）
           - topic: 主题文本
           - images: 图片文件列表

        2. application/json（无图片或 base64 图片）
           - topic: 主题文本
           - images: base64 编码的图片数组（可选）

        返回：
        - success: 是否成功
        - outline: 原始大纲文本
        - pages: 解析后的页面列表
        """
        start_time = time.time()

        try:
            # 解析请求数据
            topic, images, platform, style_id, product_images, product_names = _parse_outline_request()

            log_request('/outline', {'topic': topic, 'images': images, 'platform': platform})

            # 验证必填参数
            if not topic:
                logger.warning("大纲生成请求缺少 topic 参数")
                return api_error_response(
                    validation_error("topic 不能为空", "请输入要生成图文的主题内容。"),
                    context={"endpoint": "/api/outline"},
                )

            from backend.services.tikhub import note_references
            fields = request.form if request.mimetype == "multipart/form-data" else (request.get_json(silent=True) or {})
            try:
                raw_notes = (json.loads(fields.get("note_references", "[]"))
                             if request.mimetype == "multipart/form-data" else fields.get("note_references", []))
                linked_notes = note_references(raw_notes)
            except ValueError as exc:
                return api_error_response(validation_error("参考笔记无效", str(exc)))

            from backend.style_profiles import is_glumoo_style
            if platform == "dual" and not is_glumoo_style(style_id):
                return api_error_response(validation_error("双平台请选择 Glumoo 风格。"))
            library_choices = []
            if is_glumoo_style(style_id):
                if not product_images:
                    return api_error_response(validation_error("缺少产品素材", "请返回首页选择本次实际使用的产品。"))
                from backend.services.visual_research import resolve_references
                try:
                    ids = (json.loads(fields.get("reference_ids", "[]"))
                           if request.mimetype == "multipart/form-data" else fields.get("reference_ids", []))
                    excluded = (json.loads(fields.get("excluded_reference_ids", "[]"))
                                if request.mimetype == "multipart/form-data" else fields.get("excluded_reference_ids", []))
                    images, library_choices = resolve_references(topic, style_id, images, ids, excluded_ids=excluded)
                except ValueError as exc:
                    return api_error_response(validation_error(str(exc)))
                except OSError:
                    return api_error_response("画面参考图暂时无法读取，请稍后再试。", status=503)

            # 调用大纲生成服务
            logger.info(f"🔄 开始生成大纲，主题: {topic[:50]}...")
            outline_service = get_outline_service()
            from backend.services.studio import research_by_id
            from hashlib import sha256
            research_id = fields.get("research_id")
            study = research_by_id(research_id) if research_id else None
            if research_id and (not study or study["topic"] != topic.strip()):
                return api_error_response(validation_error("调研与当前主题不匹配", "请重新调研当前主题"))
            notes = [n["title"] for n in study["notes"] if n["id"] in study["selected"]] if study else []
            notes.extend({k: n[k] for k in ("title", "excerpt")} for n in linked_notes)
            from backend.services.studio import comparable_works
            prior = comparable_works(topic, product_names) if is_glumoo_style(style_id) else []
            result = outline_service.generate_outline(
                topic, images if images else None, platform, style_id,
                product_images=product_images, product_names=product_names, **({"research_notes": notes} if notes else {}),
                **({"comparisons": prior} if prior else {}),
                **({"reference_choices": library_choices} if library_choices else {})
            )

            # 记录结果
            elapsed = time.time() - start_time
            if result["success"]:
                if is_glumoo_style(style_id):
                    from backend.services.glumoo_product_scope import find_scope_conflict
                    conflict = find_scope_conflict(product_names, result.get('pages', []))
                    if conflict:
                        return api_error_response(validation_error("生成的大纲包含未选中的产品", conflict))
                logger.info(f"✅ 大纲生成成功，耗时 {elapsed:.2f}s，共 {len(result.get('pages', []))} 页")
                if library_choices and result.get("pages"):
                    result["pages"][0]["reference_choices"] = [item["id"] for item in library_choices]
                result["context"] = {
                    "reference_choices": library_choices,
                    "platform": platform, "style": style_id, "products": product_names,
                    "reference_hashes": [sha256(i).hexdigest() for i in images or []],
                    "note_references": linked_notes, "research": study, "comparable_history": prior, "sop_version": "2026-12-20" if platform == "dual" else "2026-11-21",
                }
                return jsonify(result), 200
            else:
                logger.error(f"❌ 大纲生成失败: {result.get('error', '未知错误')}")
                if result.get("error_code") in {
                    "insufficient_user_quota",
                    "quota_exceeded",
                }:
                    result, status = normalize_text_provider_failure(result)
                    return jsonify(result), status
                result = normalize_error_result(
                    result,
                    context={"endpoint": "/api/outline"},
                    fallback_status=500,
                )
                return jsonify(result), result["error"].get("status", 500)

        except Exception as e:
            log_error('/outline', e)
            return api_error_response(e, context={"endpoint": "/api/outline"})

    return outline_bp


def _parse_outline_request():
    """
    解析大纲生成请求

    支持两种格式：
    1. multipart/form-data - 用于文件上传
    2. application/json - 用于 base64 图片

    返回：
        tuple: (topic, images, platform) - 主题、图片列表和平台
    """
    # 检查是否是 multipart/form-data（带图片文件）
    if request.content_type and 'multipart/form-data' in request.content_type:
        topic = request.form.get('topic')
        platform = request.form.get('platform', 'xiaohongshu')
        style_id = request.form.get('style_id', 'general')
        images = []

        # 获取上传的图片文件
        if 'images' in request.files:
            files = request.files.getlist('images')
            for file in files:
                if file and file.filename:
                    image_data = file.read()
                    images.append(image_data)

        products = [file for file in request.files.getlist('product_images') if file and file.filename]
        return topic, images, platform, style_id, [file.read() for file in products], [file.filename for file in products]

    # JSON 请求（无图片或 base64 图片）
    data = request.get_json()
    topic = data.get('topic')
    platform = data.get('platform', 'xiaohongshu')
    style_id = data.get('style_id', 'general')
    images = []

    # 支持 base64 格式的图片
    images_base64 = data.get('images', [])
    if images_base64:
        for img_b64 in images_base64:
            # 移除可能的 data URL 前缀
            if ',' in img_b64:
                img_b64 = img_b64.split(',')[1]
            images.append(base64.b64decode(img_b64))

    return topic, images, platform, style_id, [], []
