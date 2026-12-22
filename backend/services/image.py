"""图片生成服务"""
import errno
import json
import logging
import os
import shutil
import threading
import time
import uuid
from io import BytesIO
from pathlib import Path
from concurrent.futures import (
    FIRST_COMPLETED,
    ThreadPoolExecutor,
    as_completed,
    wait,
)
from typing import Dict, Any, Generator, List, Optional, Tuple
from backend.config import Config
from backend.generators.factory import ImageGeneratorFactory
from backend.generators.image_provider_policy import ImageProviderPolicy
from backend.services.history import get_history_service
from backend.services.history_image_merger import HistoryImageMerger
from backend.services.image_rate_limiter import ImageRateLimiter
from backend.utils.image_compressor import compress_image

logger = logging.getLogger(__name__)


def _body_steps(pages, render, workers):
    """Yield (position, None) at start and (position, result) at completion.

    The caller processes the proof before we can schedule any other paid work.
    Later pages are independent. Only the caller updates the ordered result list.
    """
    yield 0, None
    proof = render(pages[0])
    yield 0, proof
    if not proof[1]:
        return
    if workers == 1:
        for position in range(1, len(pages)):
            yield position, None
            yield position, render(pages[position])
        return

    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {}
        position = 1
        while pending or position < len(pages):
            while position < len(pages) and len(pending) < workers:
                yield position, None
                pending[pool.submit(render, pages[position])] = position
                position += 1
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                yield pending.pop(future), future.result()


class ImageService:
    """图片生成服务类"""

    # 并发配置
    AUTO_RETRY_COUNT = 1  # 不自动重试，超时后让用户手动重试
    HEARTBEAT_INTERVAL = 20  # SSE 心跳间隔，避免长时间排队时连接被边缘节点断开
    MIN_FREE_STORAGE_MB = 96

    def __init__(self, provider_name: str = None):
        """
        初始化图片生成服务

        Args:
            provider_name: 服务商名称，如果为None则使用配置文件中的激活服务商
        """
        logger.debug("初始化 ImageService...")

        # 获取服务商配置
        if provider_name is None:
            provider_name = Config.get_active_image_provider()

        logger.info(f"使用图片服务商: {provider_name}")
        provider_config = Config.get_image_provider_config(provider_name)

        # 创建生成器实例
        provider_type = provider_config.get('type', provider_name)
        logger.debug(f"创建生成器: type={provider_type}")
        self.generator = ImageGeneratorFactory.create(provider_type, provider_config)

        # 保存配置信息
        self.provider_name = provider_name
        self.provider_config = provider_config
        self.policy = ImageProviderPolicy.from_config(
            provider_config,
            default_model=provider_config.get('model', 'default-model'),
        )
        self.worker_count = self.policy.worker_count
        self.rate_limiter = ImageRateLimiter(
            max_concurrent=self.worker_count,
            interval_seconds=self.policy.request_interval_seconds,
        )
        self.history_service = get_history_service()
        self.min_free_storage_bytes = max(
            32,
            int(provider_config.get(
                'min_free_storage_mb',
                os.getenv('HISTORY_MIN_FREE_MB', self.MIN_FREE_STORAGE_MB)
            ))
        ) * 1024 * 1024
        # 检查是否启用短 prompt 模式
        self.use_short_prompt = provider_config.get('short_prompt', False)

        # 加载提示词模板
        self.prompt_template = self._load_prompt_template()
        self.prompt_template_short = self._load_prompt_template(short=True)

        # 历史记录根目录
        self.history_root_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
            "history"
        )
        os.makedirs(self.history_root_dir, exist_ok=True)

        # 当前任务的输出目录（每个任务一个子文件夹）
        self.current_task_dir = None

        # 存储任务状态（用于重试）
        self._task_states: Dict[str, Dict] = {}

        logger.info(f"ImageService 初始化完成: provider={provider_name}, type={provider_type}")

    @staticmethod
    def _count_generated(generated_images: List[str]) -> int:
        return sum(1 for filename in generated_images if filename)

    @staticmethod
    def _remember_generated(generated_images: List[str], index: int, filename: str, total: int):
        target_len = max(len(generated_images), total, index + 1)
        while len(generated_images) < target_len:
            generated_images.append("")
        generated_images[index] = filename

    def _get_free_storage_bytes(self) -> int:
        """Return free bytes on the filesystem that stores generated images."""
        return shutil.disk_usage(self.history_root_dir).free

    def _get_task_dir(self, task_id: str) -> str:
        """Resolve a task directory without relying on shared mutable request state."""
        history_root = getattr(self, "history_root_dir", None)
        if history_root:
            return os.path.join(history_root, task_id)

        current_task_dir = getattr(self, "current_task_dir", None)
        if current_task_dir:
            return current_task_dir

        raise ValueError("任务目录未设置")

    def _ensure_storage_available(self, task_id: str) -> None:
        required = getattr(self, "min_free_storage_bytes", self.MIN_FREE_STORAGE_MB * 1024**2)
        if self._get_free_storage_bytes() < required:
            raise OSError(errno.ENOSPC, self._storage_error_message())

    def _is_storage_error(self, error: Optional[str]) -> bool:
        if not error:
            return False
        error_text = str(error).lower()
        return (
            "errno 28" in error_text
            or "no space left on device" in error_text
            or "存储空间不足" in str(error)
            or "磁盘空间不足" in str(error)
        )

    def _storage_error_message(self) -> str:
        return (
            "服务器图片存储空间不足，本轮已停止生成，避免继续产生图片费用。"
            "请到历史记录下载作品备份，并扩充存储空间。"
        )

    @staticmethod
    def _is_upstream_busy_error(error: Optional[str]) -> bool:
        if not error:
            return False
        error_text = str(error).lower()
        return any(marker in error_text for marker in (
            "429",
            "rate limit",
            "resource_exhausted",
            "too many requests",
            "限流",
            "上游繁忙",
        ))

    def _load_prompt_template(self, short: bool = False) -> str:
        """加载 Prompt 模板"""
        filename = "image_prompt_short.txt" if short else "image_prompt.txt"
        prompt_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "prompts",
            filename
        )
        if not os.path.exists(prompt_path):
            # 如果短模板不存在，返回空字符串
            return ""
        with open(prompt_path, "r", encoding="utf-8") as f:
            return f.read()

    def _save_image(self, image_data: bytes, filename: str, task_dir: str = None) -> str:
        """
        保存图片到本地，同时生成缩略图

        Args:
            image_data: 图片二进制数据
            filename: 文件名
            task_dir: 任务目录（如果为None则使用当前任务目录）

        Returns:
            保存的文件路径
        """
        if task_dir is None:
            task_dir = self.current_task_dir

        if task_dir is None:
            raise ValueError("任务目录未设置")

        def write_atomic(path: str, data: bytes) -> None:
            temp_path = f"{path}.part-{uuid.uuid4().hex[:8]}"
            try:
                with open(temp_path, "wb") as output_file:
                    output_file.write(data)
                os.replace(temp_path, path)
            finally:
                if os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except OSError:
                        logger.warning("清理未完成图片文件失败: %s", temp_path)

        # 原子保存原图，失败时不会破坏用户正在重试的旧图片
        filepath = os.path.join(task_dir, filename)
        write_atomic(filepath, image_data)

        # 缩略图不是生成成功的必要条件；空间突发不足时仍保留可用原图
        try:
            thumbnail_data = compress_image(image_data, max_size_kb=50)
            thumbnail_filename = f"thumb_{filename}"
            thumbnail_path = os.path.join(task_dir, thumbnail_filename)
            write_atomic(thumbnail_path, thumbnail_data)
        except OSError as error:
            if not self._is_storage_error(str(error)):
                raise
            logger.warning("缩略图保存失败，回退使用原图: %s", error)

        return filepath

    def _generate_single_image(
        self,
        page: Dict,
        task_id: str,
        reference_image: Optional[bytes] = None,
        retry_count: int = 0,
        full_outline: str = "",
        user_images: Optional[List[bytes]] = None,
        user_topic: str = "",
        record_id: Optional[str] = None,
        total_count: Optional[int] = None,
        layout_mimic_mode: bool = False,
        platform: str = "xiaohongshu",
        style_id: str = "general",
        product_images: Optional[List[bytes]] = None,
        product_names: Optional[List[str]] = None,
    ) -> Tuple[int, bool, Optional[str], Optional[str]]:
        """
        生成单张图片（带自动重试）

        Args:
            page: 页面数据
            task_id: 任务ID
            reference_image: 参考图片（封面图）
            retry_count: 当前重试次数
            full_outline: 完整的大纲文本
            user_images: 用户上传的参考图片列表
            user_topic: 用户原始输入

        Returns:
            (index, success, filename, error_message)
        """
        index = page["index"]
        page_type = page["type"]
        page_content = page["content"]

        try:
            logger.debug(f"生成图片 [{index}]: type={page_type}")

            if platform == "dual":
                state = self._task_states[task_id]
                if not 0 <= index < 6 or page_content != state["pages"][index]["content"]:
                    raise ValueError("重试页面与已确认大纲不一致。")
                if index and not (Path(self._get_task_dir(task_id)) / "0.png").exists():
                    raise ValueError("请先完成第一张正文图。")
                page = state["pages"][index]
                reference_image = None
                user_images, product_images = state["user_images"], state["product_images"]
                product_names = state["product_names"]

            # 根据配置选择模板（短 prompt 或完整 prompt）
            from backend.style_profiles import is_glumoo_style
            if is_glumoo_style(style_id):
                if platform == "instagram" and page_type != "cover":
                    from backend.services.glumoo_postprocess import instagram_body_lines
                    instagram_body_lines(page_content)
                from backend.services.glumoo_postprocess import photography_brief
                image_format = (
                    "Create one premium Glumoo editorial composition using photographic fragments. "
                    if style_id == "glumoo_11" else
                    "Create one premium, photorealistic Glumoo pet lifestyle campaign photograph. "
                )
                prompt = (
                    image_format +
                    "The first reference is the sole composition and photography reference; "
                    "subsequent images are product identity references. Interpret the scene naturally, "
                    "with depth, believable light, tactile materials and meaningful human-pet interaction. "
                    "Do not draw headlines, captions, labels, diagrams, icons, stickers, cards, "
                    "infographics or watermarks; preserve the real product packaging identity. "
                    f"\n主题：{user_topic}\n本页拍摄方案：\n{photography_brief(page_content)}"
                )
                from backend.services.glumoo_product_scope import product_scope_instruction
                prompt += "\n\n" + product_scope_instruction(product_names or [])
                prompt += "\n严格保留主题指定的宠物种类，不能跟随摄影参考图改变物种。"
                prompt += page.get("reference_guidance", "")
                prompt += "\n只生成摄影底图。除产品原包装印刷外，整个画面不得出现文字，底部只保留自然场景。"
            elif platform == "instagram":
                prompt = (
                    "Create one portrait 4:5 Instagram carousel slide. Set the approved English slide title "
                    "and audience-facing copy in legible, mobile-friendly type. Use the visual description "
                    "as art direction. Preserve the product packaging as photographed.\n"
                    f"Slide role: {page_type}\nApproved slide brief:\n{page_content}"
                )
            elif self.use_short_prompt and self.prompt_template_short:
                # 短 prompt 模式：只包含页面类型和内容
                prompt = self.prompt_template_short.format(
                    page_content=page_content,
                    page_type=page_type
                )
                logger.debug(f"  使用短 prompt 模式 ({len(prompt)} 字符)")
            else:
                # 完整 prompt 模式：包含大纲和用户需求
                prompt = self.prompt_template.format(
                    page_content=page_content,
                    page_type=page_type,
                    full_outline=full_outline,
                    user_topic=user_topic if user_topic else "未提供"
                )

            from backend.style_profiles import get_image_style_instruction
            style_instruction = get_image_style_instruction(
                style_id,
                page_type=page_type,
                page_index=index,
                total_count=total_count,
                topic=user_topic, platform=platform,
            )
            if style_instruction:
                prompt += f"\n\n本次视觉风格要求：\n{style_instruction}"

            aspect_ratio = (
                "4:5" if platform == "instagram"
                else self.provider_config.get('default_aspect_ratio', '3:4')
            )

            # 调用生成器生成图片。所有路径共用 limiter，避免批量和重试打爆上游。
            with self.rate_limiter.acquire():
                if self.provider_config.get('type') == 'google_genai':
                    logger.debug(f"  使用 Google GenAI 生成器")
                    image_data = self.generator.generate_image(
                        prompt=prompt,
                        aspect_ratio=aspect_ratio,
                        temperature=self.provider_config.get('temperature', 1.0),
                        model=self.provider_config.get('model', 'gemini-3-pro-image-preview'),
                        reference_image=reference_image,
                        layout_mimic_mode=layout_mimic_mode,
                    )
                elif self.provider_config.get('type') == 'image_api':
                    logger.debug(f"  使用 Image API 生成器")
                    # Image API 支持多张参考图片
                    # 组合参考图片：用户上传的图片 + 封面图
                    reference_images = []
                    if user_images:
                        from backend.style_profiles import is_glumoo_style
                        if is_glumoo_style(style_id) and page_type != "cover":
                            # Glumoo clean-input rule: one bound main reference per body page.
                            import re
                            match = re.search(r"(?:绑定的)?主?参考图(?:序号)?\s*[：:#]?\s*([1-6])", page_content)
                            reference_index = int(match.group(1)) - 1 if match else index % len(user_images)
                            slot = page.get("reference_number")
                            if isinstance(slot, int) and 1 <= slot <= len(user_images):
                                reference_index = slot - 1
                            reference_images.append(user_images[reference_index])
                        else:
                            reference_images.extend(user_images)
                    if product_images:
                        reference_images.extend(product_images)
                    if reference_image:
                        reference_images.append(reference_image)

                    from backend.generators.image_api import ImageModelUnavailable
                    from backend.services.studio import setting
                    models = [self.provider_config.get('model', 'nano-banana-2')]
                    if self.provider_config.get("model_order"):
                        models = setting("cpa_models", self.provider_config["model_order"])
                    attempts = []
                    trace = {}
                    for model in models:
                        attempts.append(model)
                        try:
                            image_data = self.generator.generate_image(
                                prompt=prompt, aspect_ratio=aspect_ratio,
                                temperature=self.provider_config.get('temperature', 1.0),
                                model=model, reference_images=reference_images or None, generation_trace=trace,
                                job_dir=Path(self._get_task_dir(task_id)) / "upstream" / str(int(index)),
                            )
                            break
                        except ImageModelUnavailable:
                            if model == models[-1]:
                                raise
                            logger.warning("图片模型暂不可用，切换下一顺位: %s", model)
                else:
                    logger.debug(f"  使用 OpenAI 兼容生成器")
                    image_data = self.generator.generate_image(
                        prompt=prompt,
                        size=self.provider_config.get('default_size', '1024x1024'),
                        model=self.provider_config.get('model'),
                        quality=self.provider_config.get('quality', 'standard'),
                    )

            if platform == "instagram" and self.provider_config.get("type") != "image_api":
                from backend.generators.image_api import ImageApiGenerator
                image_data = ImageApiGenerator._normalize_output_aspect_ratio(image_data, "4:5")

            # 保存到 task_id 对应目录，避免多个批次同时生成时串目录
            filename = f"{index}.png"
            task_dir = self._get_task_dir(task_id)
            os.makedirs(task_dir, exist_ok=True)
            if platform == "dual":
                from backend.services.dual import render_pair
                if index == 0:
                    if (Path(task_dir) / "6.png").exists():
                        render_pair(self, task_dir, state["content"], 6, image_data)
                    self._save_image(image_data, "_cover_source.png", task_dir)
                render_pair(self, task_dir, state["content"], index, image_data)
            else:
                self._save_image(image_data, filename, task_dir)
            if self.provider_config.get("type") == "image_api" and trace:
                from hashlib import sha256
                native_dir = Path(task_dir) / "native"
                native_dir.mkdir(exist_ok=True)
                source = trace.pop("source")
                native = native_dir / f"{index}.{trace['format']}"
                temporary = native.with_suffix(f".{uuid.uuid4().hex}.tmp")
                temporary.write_bytes(source)
                os.replace(temporary, native)
                receipt = Path(task_dir) / f"{index}.model.json"
                temp = receipt.with_suffix(f".{uuid.uuid4().hex}.tmp")
                trace.update(model=model, attempted=attempts, style=style_id,
                             native_file=native.name, prompt=prompt, products=product_names or [],
                             references=[sha256(r).hexdigest() for r in reference_images])
                temp.write_text(json.dumps(trace, ensure_ascii=False))
                os.replace(temp, receipt)
            logger.info(f"✅ 图片 [{index}] 生成成功: {filename}")

            if record_id:
                self.history_service.merge_generated_image(
                    record_id,
                    task_id,
                    index,
                    filename,
                    total_count=total_count,
                )

            return (index, True, filename, None)

        except Exception as e:
            error_msg = str(e)
            logger.error(f"❌ 图片 [{index}] 生成失败: {error_msg[:200]}")
            return (index, False, None, error_msg)

    def generate_images(
        self,
        pages: list,
        task_id: str = None,
        full_outline: str = "",
        user_images: Optional[List[bytes]] = None,
        user_topic: str = "",
        record_id: Optional[str] = None,
        force: bool = False,
        layout_mimic_mode: bool = False,
        platform: str = "xiaohongshu",
        style_id: str = "general",
        product_images: Optional[List[bytes]] = None,
        product_names: Optional[List[str]] = None,
    ) -> Generator[Dict[str, Any], None, None]:
        """
        生成图片（生成器，支持 SSE 流式返回）
        优化版本：先生成封面，然后并发生成其他页面

        Args:
            pages: 页面列表
            task_id: 任务 ID（可选）
            full_outline: 完整的大纲文本（用于保持风格一致）
            user_images: 用户上传的参考图片列表（可选）
            user_topic: 用户原始输入（用于保持意图一致）

        Yields:
            进度事件字典
        """
        if record_id and not force:
            cached_events = self.get_cached_generation_events(record_id, pages)
            if cached_events:
                for event in cached_events:
                    yield event
                return

        if task_id is None and record_id:
            record = self.history_service.get_record(record_id, sync_images=True)
            task_id = record.get("images", {}).get("task_id") if record else None

        if task_id is None:
            task_id = f"task_{uuid.uuid4().hex[:8]}"

        logger.info(f"开始图片生成任务: task_id={task_id}, pages={len(pages)}")

        try:
            self._ensure_storage_available(task_id)
        except OSError as error:
            message = self._storage_error_message()
            logger.error("图片生成任务存储预检失败: task=%s, error=%s", task_id, error)
            for page in pages:
                yield {
                    "event": "error",
                    "data": {
                        "index": page["index"],
                        "status": "error",
                        "message": message,
                        "retryable": True,
                        "phase": "cover" if page.get("type") == "cover" else "content",
                    },
                }
            yield {
                "event": "finish",
                "data": {
                    "success": False,
                    "task_id": task_id,
                    "images": [],
                    "total": len(pages),
                    "completed": 0,
                    "failed": len(pages),
                    "failed_indices": [page["index"] for page in pages],
                },
            }
            return

        # 创建任务专属目录
        task_dir = self._get_task_dir(task_id)
        os.makedirs(task_dir, exist_ok=True)
        from backend.services.history import atomic_json
        atomic_json(Path(task_dir) / "_publication.json", {"platform": platform, "style_id": style_id})
        logger.debug(f"任务目录: {task_dir}")

        total = len(pages)
        generated_images = [""] * total
        failed_pages = []
        cover_image_data = None

        # 压缩用户上传的参考图到200KB以内（减少内存和传输开销）
        compressed_user_images = None
        if user_images:
            compressed_user_images = [compress_image(img, max_size_kb=200) for img in user_images]
        compressed_product_images = None
        if product_images:
            compressed_product_images = [
                compress_image(img, max_size_kb=1500) for img in product_images
            ]

        # 初始化任务状态
        self._task_states[task_id] = {
            "pages": pages,
            "generated": {},
            "failed": {},
            "cover_image": None,
            "full_outline": full_outline,
            "user_images": compressed_user_images,
            "product_images": compressed_product_images,
            "product_names": product_names or [],
            "user_topic": user_topic,
            "layout_mimic_mode": layout_mimic_mode,
            "platform": platform,
            "style_id": style_id,
        }

        if platform == "dual":
            from backend.services.dual import persist_inputs
            state = self._task_states[task_id]
            state["content"] = self.history_service.get_record(record_id, sync_images=False)["content"]
            persist_inputs(task_dir, state, state["content"])
            self.history_service.update_record(record_id, images={"task_id": task_id, "generated": []})

        from backend.style_profiles import is_glumoo_style
        if is_glumoo_style(style_id):
            body_pages = [page for page in pages if page.get("type") != "cover"]
            cover_pages = [page for page in pages if page.get("type") == "cover"]
            # Current SOP: six body images first; the accepted proof image then becomes
            # the sole visual source for the derived cover.
            if len(body_pages) != 6 or len(cover_pages) != 1:
                message = "Glumoo 大纲必须包含 6 张正文和 1 张末位封面，请重新生成大纲。"
                for page in pages:
                    failed_pages.append(page)
                    self._task_states[task_id]["failed"][page["index"]] = message
                    yield {"event": "error", "data": {
                        "index": page["index"], "status": "error", "message": message,
                        "retryable": False, "phase": "cover" if page.get("type") == "cover" else "content",
                    }}
                yield {"event": "finish", "data": {
                    "success": False, "task_id": task_id, "images": generated_images,
                    "total": total, "completed": 0, "failed": len(pages),
                    "failed_indices": [page["index"] for page in pages],
                }}
                return

            def render_body(page):
                return self._generate_single_image(
                    page, task_id, reference_image=None, full_outline=full_outline,
                    user_images=compressed_user_images, user_topic=user_topic,
                    record_id=record_id, total_count=total,
                    layout_mimic_mode=layout_mimic_mode, platform=platform, style_id=style_id,
                    product_images=compressed_product_images,
                    product_names=product_names,
                )

            proof_image_data = None
            workers = min(2, self.worker_count) if platform == "dual" else 1
            for position, result in _body_steps(body_pages, render_body, workers):
                page = body_pages[position]
                if result is None:
                    yield {"event": "progress", "data": {
                        "index": page["index"], "status": "generating",
                        "message": "正在生成第一张底图..." if position == 0 else "正在生成正文...",
                        "current": position + 1, "total": total, "phase": "content",
                    }}
                    continue
                index, success, filename, error = result
                if not success:
                    failed_pages.append(page)
                    self._task_states[task_id]["failed"][index] = error
                    yield {"event": "error", "data": {
                        "index": index, "status": "error", "message": error,
                        "retryable": True, "phase": "content",
                    }}
                    if position == 0:
                        for pending_page in body_pages[1:]:
                            failed_pages.append(pending_page)
                            self._task_states[task_id]["failed"][pending_page["index"]] = "证明图失败，后续正文暂停。"
                            yield {"event": "error", "data": {
                                "index": pending_page["index"], "status": "error",
                                "message": "证明图失败，后续正文暂停。", "retryable": True, "phase": "content",
                            }}
                        break
                    continue
                from backend.services.glumoo_postprocess import render_body_text
                body_path = os.path.join(task_dir, filename)
                if position == 0:
                    raw_cover_source_path = os.path.join(task_dir, "_cover_source.png")
                    if platform != "dual":
                        shutil.copyfile(body_path, raw_cover_source_path)
                    with open(raw_cover_source_path, "rb") as proof_file:
                        proof_image_data = compress_image(proof_file.read(), max_size_kb=200)
                    self._task_states[task_id]["cover_image"] = proof_image_data
                if platform != "dual":
                    render_body_text(body_path, page.get("content", ""), platform)
                    with open(body_path, "rb") as rendered_body:
                        self._save_image(rendered_body.read(), filename, task_dir)
                self._remember_generated(generated_images, index, filename, total)
                self._task_states[task_id]["generated"][index] = filename
                yield {"event": "complete", "data": {
                    "index": index, "status": "done",
                    "image_url": f"/api/images/{task_id}/{filename}", "phase": "content",
                }}

            cover_page = cover_pages[0]
            if failed_pages or proof_image_data is None:
                message = "正文尚未全部通过，按 Glumoo SOP 暂不派生封面；请先重试失败正文。"
                failed_pages.append(cover_page)
                self._task_states[task_id]["failed"][cover_page["index"]] = message
                yield {"event": "error", "data": {
                    "index": cover_page["index"], "status": "error", "message": message,
                    "retryable": True, "phase": "cover",
                }}
            else:
                yield {"event": "progress", "data": {
                    "index": cover_page["index"], "status": "generating",
                    "message": "六张正文已完成，正在从证明图派生封面...",
                    "current": 7, "total": total, "phase": "cover",
                }}
                index = cover_page["index"]
                try:
                    index, success, filename, error = self._derive_glumoo_cover(
                        task_id, cover_page, user_topic, record_id, total
                    )
                    if not success:
                        raise ValueError(error)
                    self._remember_generated(generated_images, index, filename, total)
                    self._task_states[task_id]["generated"][index] = filename
                    yield {"event": "complete", "data": {
                        "index": index, "status": "done",
                        "image_url": f"/api/images/{task_id}/{filename}", "phase": "cover",
                    }}
                except Exception as cover_error:
                    error = str(cover_error)
                    failed_pages.append(cover_page)
                    self._task_states[task_id]["failed"][index] = error
                    yield {"event": "error", "data": {
                        "index": index, "status": "error", "message": error,
                        "retryable": True, "phase": "cover",
                    }}

            yield {"event": "finish", "data": {
                "success": len(failed_pages) == 0, "task_id": task_id,
                "images": generated_images, "total": total,
                "completed": self._count_generated(generated_images),
                "failed": len(failed_pages),
                "failed_indices": [page["index"] for page in failed_pages],
            }}
            return

        # ==================== 第一阶段：生成封面 ====================
        cover_page = None
        other_pages = []

        for page in pages:
            if page["type"] == "cover":
                cover_page = page
            else:
                other_pages.append(page)

        # 如果没有封面，使用第一页作为封面
        if cover_page is None and len(pages) > 0:
            cover_page = pages[0]
            other_pages = pages[1:]

        if cover_page:
            # 发送封面生成进度
            yield {
                "event": "progress",
                "data": {
                    "index": cover_page["index"],
                    "status": "generating",
                    "message": "正在生成封面...",
                    "current": 1,
                    "total": total,
                    "phase": "cover"
                }
            }

            # 生成封面（使用用户上传的图片作为参考）
            index, success, filename, error = self._generate_single_image(
                cover_page, task_id, reference_image=None, full_outline=full_outline,
                user_images=compressed_user_images, user_topic=user_topic,
                record_id=record_id, total_count=total,
                layout_mimic_mode=layout_mimic_mode, platform=platform,
                style_id=style_id
            )

            if success:
                self._remember_generated(generated_images, index, filename, total)
                self._task_states[task_id]["generated"][index] = filename

                # 读取封面图片作为参考，并立即压缩到200KB以内
                cover_path = os.path.join(task_dir, filename)
                with open(cover_path, "rb") as f:
                    cover_image_data = f.read()

                # 压缩封面图（减少内存占用和后续传输开销）
                cover_image_data = compress_image(cover_image_data, max_size_kb=200)
                self._task_states[task_id]["cover_image"] = cover_image_data

                yield {
                    "event": "complete",
                    "data": {
                        "index": index,
                        "status": "done",
                        "image_url": f"/api/images/{task_id}/{filename}",
                        "phase": "cover"
                    }
                }
            else:
                storage_error = self._is_storage_error(error)
                if storage_error:
                    error = self._storage_error_message()
                failed_pages.append(cover_page)
                self._task_states[task_id]["failed"][index] = error

                yield {
                    "event": "error",
                    "data": {
                        "index": index,
                        "status": "error",
                        "message": error,
                        "retryable": True,
                        "phase": "cover"
                    }
                }

                if self._is_upstream_busy_error(error) or storage_error:
                    if storage_error:
                        skipped_message = self._storage_error_message()
                    else:
                        skipped_message = (
                            "图片服务上游繁忙，封面多次重试仍失败。本轮已暂停后续页面生成，"
                            "请稍等 1-3 分钟后点击重试。"
                        )
                    logger.warning(f"暂停后续图片生成: {skipped_message}")
                    for page in other_pages:
                        failed_pages.append(page)
                        self._task_states[task_id]["failed"][page["index"]] = skipped_message
                        yield {
                            "event": "error",
                            "data": {
                                "index": page["index"],
                                "status": "error",
                                "message": skipped_message,
                                "retryable": True,
                                "phase": "content"
                            }
                        }
                    other_pages = []
        # ==================== 第二阶段：生成其他页面 ====================
        if other_pages:
            high_concurrency = self.worker_count > 1

            if high_concurrency:
                # 高并发模式：并行生成
                yield {
                    "event": "progress",
                    "data": {
                        "status": "batch_start",
                        "message": f"开始并发生成 {len(other_pages)} 页内容...",
                        "current": self._count_generated(generated_images),
                        "total": total,
                        "phase": "content"
                    }
                }

                # 使用线程池并发生成
                with ThreadPoolExecutor(max_workers=self.worker_count) as executor:
                    # 提交所有任务
                    future_to_page = {
                        executor.submit(
                            self._generate_single_image,
                            page,
                            task_id,
                            cover_image_data,  # 使用封面作为参考
                            0,  # retry_count
                            full_outline,  # 传入完整大纲
                            compressed_user_images,  # 用户上传的参考图片（已压缩）
                            user_topic,  # 用户原始输入
                            record_id,
                            total,
                            layout_mimic_mode,
                            platform,
                            style_id,
                        ): page
                        for page in other_pages
                    }

                    # 发送每个页面的进度
                    for page in other_pages:
                        yield {
                            "event": "progress",
                            "data": {
                                "index": page["index"],
                                "status": "generating",
                                "current": self._count_generated(generated_images) + 1,
                                "total": total,
                                "phase": "content"
                            }
                        }

                    # 收集结果
                    for future in as_completed(future_to_page):
                        page = future_to_page[future]
                        try:
                            index, success, filename, error = future.result()

                            if success:
                                self._remember_generated(generated_images, index, filename, total)
                                self._task_states[task_id]["generated"][index] = filename

                                yield {
                                    "event": "complete",
                                    "data": {
                                        "index": index,
                                        "status": "done",
                                        "image_url": f"/api/images/{task_id}/{filename}",
                                        "phase": "content"
                                    }
                                }
                            else:
                                failed_pages.append(page)
                                self._task_states[task_id]["failed"][index] = error

                                yield {
                                    "event": "error",
                                    "data": {
                                        "index": index,
                                        "status": "error",
                                        "message": error,
                                        "retryable": True,
                                        "phase": "content"
                                    }
                                }

                        except Exception as e:
                            failed_pages.append(page)
                            error_msg = str(e)
                            self._task_states[task_id]["failed"][page["index"]] = error_msg

                            yield {
                                "event": "error",
                                "data": {
                                    "index": page["index"],
                                    "status": "error",
                                    "message": error_msg,
                                    "retryable": True,
                                    "phase": "content"
                                }
                            }
            else:
                # 顺序模式：逐个生成
                yield {
                    "event": "progress",
                    "data": {
                        "status": "batch_start",
                        "message": f"开始顺序生成 {len(other_pages)} 页内容...",
                        "current": self._count_generated(generated_images),
                        "total": total,
                        "phase": "content"
                    }
                }

                for page in other_pages:
                    # 发送生成进度
                    yield {
                        "event": "progress",
                        "data": {
                            "index": page["index"],
                            "status": "generating",
                            "current": self._count_generated(generated_images) + 1,
                            "total": total,
                            "phase": "content"
                        }
                    }

                    # 生成单张图片
                    index, success, filename, error = self._generate_single_image(
                        page,
                        task_id,
                        cover_image_data,
                        0,
                        full_outline,
                        compressed_user_images,
                        user_topic,
                        record_id,
                        total,
                        layout_mimic_mode,
                        platform,
                        style_id,
                    )

                    if success:
                        self._remember_generated(generated_images, index, filename, total)
                        self._task_states[task_id]["generated"][index] = filename

                        yield {
                            "event": "complete",
                            "data": {
                                "index": index,
                                "status": "done",
                                "image_url": f"/api/images/{task_id}/{filename}",
                                "phase": "content"
                            }
                        }
                    else:
                        failed_pages.append(page)
                        self._task_states[task_id]["failed"][index] = error

                        yield {
                            "event": "error",
                            "data": {
                                "index": index,
                                "status": "error",
                                "message": error,
                                "retryable": True,
                                "phase": "content"
                            }
                        }

        # ==================== 完成 ====================
        yield {
            "event": "finish",
            "data": {
                "success": len(failed_pages) == 0,
                "task_id": task_id,
                "images": generated_images,
                "total": total,
                "completed": self._count_generated(generated_images),
                "failed": len(failed_pages),
                "failed_indices": [p["index"] for p in failed_pages]
            }
        }

    def get_cached_generation_events(self, record_id: str, pages: list) -> List[Dict[str, Any]]:
        record = self.history_service.get_record(record_id, sync_images=True)
        if not record:
            return []

        images = record.get("images") or {}
        task_id = images.get("task_id")
        generated = images.get("generated") or []
        if not task_id or not HistoryImageMerger.has_images(generated):
            return []

        total = len(pages)
        completed = 0
        failed_indices = []
        events: List[Dict[str, Any]] = []

        for page in pages:
            index = page.get("index")
            filename = generated[index] if isinstance(index, int) and index < len(generated) else ""
            if filename:
                completed += 1
                events.append({
                    "event": "complete",
                    "data": {
                        "index": index,
                        "status": "done",
                        "image_url": f"/api/images/{task_id}/{filename}",
                        "phase": "cached",
                        "cached": True,
                    }
                })
            else:
                failed_indices.append(index)
                events.append({
                    "event": "error",
                    "data": {
                        "index": index,
                        "status": "error",
                        "message": "历史记录中缺少该页图片，可手动补全",
                        "retryable": True,
                        "phase": "cached",
                        "cached": True,
                    }
                })

        events.append({
            "event": "finish",
            "data": {
                "success": len(failed_indices) == 0,
                "task_id": task_id,
                "images": generated,
                "total": total,
                "completed": completed,
                "failed": len(failed_indices),
                "failed_indices": failed_indices,
                "cached": True,
            }
        })
        return events

    def _publication_settings(self, task_id):
        state = self._task_states.get(task_id)
        if state is None:
            path = Path(self._get_task_dir(task_id)) / "_publication.json"
            state = json.loads(path.read_text()) if path.is_file() else {}
        return state.get("platform", "xiaohongshu"), state.get("style_id", "general")

    def _derive_glumoo_cover(
        self,
        task_id: str,
        page: Dict,
        user_topic: str,
        record_id: Optional[str],
        total_count: Optional[int],
    ) -> Tuple[int, bool, Optional[str], Optional[str]]:
        """Rebuild a Glumoo cover from an accepted body proof without another model call."""
        from backend.services.glumoo_postprocess import cover_copy, render_cover

        task_dir = self._get_task_dir(task_id)
        proof_path = Path(task_dir) / "_cover_source.png"
        index = page.get("index", 0)
        state = self._task_states.get(task_id, {})
        if not proof_path.is_file():
            # A previously typeset body includes its own caption. Only use an original.
            proof_index = next((p["index"] for p in state.get("pages", [])
                                if p.get("type") != "cover"), 0)
            native_dir = Path(task_dir) / "native"
            proof_path = next((native_dir / f"{proof_index}.{ext}" for ext in ("png", "jpg", "jpeg", "webp")
                               if (native_dir / f"{proof_index}.{ext}").is_file()), None)
            if proof_path is None:
                return index, False, None, "缺少未排字的正文底图，请先重试第 1 张正文。"

        filename = f"{index}.png"
        cover = BytesIO()
        platform, _ = self._publication_settings(task_id)
        try:
            if platform == "dual":
                from backend.services.dual import render_pair
                if index != 6 or not all((Path(task_dir) / f"{i}.png").is_file() for i in range(6)):
                    raise ValueError("请先补全六张正文。")
                render_pair(self, task_dir, state["content"], index, proof_path.read_bytes())
            else:
                title, subtitle = cover_copy(page.get("content", ""), user_topic, state.get("product_names") or [], platform)
                render_cover(proof_path, cover, title, subtitle, platform)
                self._save_image(cover.getvalue(), filename, task_dir)
        except ValueError as error:
            return index, False, None, str(error)
        if record_id:
            self.history_service.merge_generated_image(
                record_id, task_id, index, filename, total_count=total_count
            )
        return index, True, filename, None

    def retry_single_image(
        self,
        task_id: str,
        page: Dict,
        use_reference: bool = True,
        full_outline: str = "",
        user_topic: str = "",
        record_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        重试生成单张图片

        Args:
            task_id: 任务ID
            page: 页面数据
            use_reference: 是否使用封面作为参考
            full_outline: 完整大纲文本（从前端传入）
            user_topic: 用户原始输入（从前端传入）

        Returns:
            生成结果
        """
        try:
            self._ensure_storage_available(task_id)
        except OSError as error:
            logger.error("单图重试存储预检失败: task=%s, error=%s", task_id, error)
            return {
                "success": False,
                "index": page.get("index"),
                "error": self._storage_error_message(),
                "retryable": True,
            }

        task_dir = self._get_task_dir(task_id)
        os.makedirs(task_dir, exist_ok=True)

        reference_image = None
        user_images = None
        product_images = None
        product_names = None

        # 首先尝试从任务状态中获取上下文
        if task_id in self._task_states:
            task_state = self._task_states[task_id]
            if use_reference:
                reference_image = task_state.get("cover_image")
            # 如果没有传入上下文，则使用任务状态中的
            if not full_outline:
                full_outline = task_state.get("full_outline", "")
            if not user_topic:
                user_topic = task_state.get("user_topic", "")
            user_images = task_state.get("user_images")
            product_images = task_state.get("product_images")
            product_names = task_state.get("product_names")

        # 如果任务状态中没有封面图，尝试从文件系统加载
        if use_reference and reference_image is None:
            cover_path = os.path.join(task_dir, "0.png")
            if os.path.exists(cover_path):
                with open(cover_path, "rb") as f:
                    cover_data = f.read()
                # 压缩封面图到 200KB
                reference_image = compress_image(cover_data, max_size_kb=200)

        total_count = None
        layout_mimic_mode = False
        platform, style_id = self._publication_settings(task_id)
        if task_id in self._task_states:
            task_state = self._task_states[task_id]
            total_count = len(task_state.get("pages", []))
            layout_mimic_mode = task_state.get("layout_mimic_mode", False)

        from backend.style_profiles import is_glumoo_style
        if page.get("type") == "cover" and (is_glumoo_style(style_id) or (Path(task_dir) / "_cover_source.png").is_file()):
            index, success, filename, error = self._derive_glumoo_cover(
                task_id, page, user_topic, record_id, total_count
            )
        else:
            index, success, filename, error = self._generate_single_image(
                page,
                task_id,
                reference_image,
                0,
                full_outline,
                user_images,
                user_topic,
                record_id,
                total_count,
                layout_mimic_mode,
                platform,
                style_id,
                product_images,
                product_names,
            )

        if success:
            if platform != "dual" and is_glumoo_style(style_id) and page.get("type") != "cover":
                from backend.services.glumoo_postprocess import render_body_text
                image_path = os.path.join(task_dir, filename)
                if index == 0:
                    shutil.copyfile(image_path, os.path.join(task_dir, "_cover_source.png"))
                render_body_text(image_path, page.get("content", ""), platform)
                with open(image_path, "rb") as rendered_body:
                    self._save_image(rendered_body.read(), filename, task_dir)
            if task_id in self._task_states:
                self._task_states[task_id]["generated"][index] = filename
                if index in self._task_states[task_id]["failed"]:
                    del self._task_states[task_id]["failed"][index]

            return {
                "success": True,
                "index": index,
                "image_url": f"/api/images/{task_id}/{filename}"
            }
        else:
            return {
                "success": False,
                "index": index,
                "error": error,
                "retryable": True
            }

    def retry_failed_images(
        self,
        task_id: str,
        pages: List[Dict],
        record_id: Optional[str] = None
    ) -> Generator[Dict[str, Any], None, None]:
        """
        批量重试失败的图片

        Args:
            task_id: 任务ID
            pages: 需要重试的页面列表

        Yields:
            进度事件
        """
        task_dir = self._get_task_dir(task_id)
        os.makedirs(task_dir, exist_ok=True)

        # 获取参考图和上下文
        reference_image = None
        user_images = None
        product_images = None
        product_names = None
        user_topic = ""
        layout_mimic_mode = False
        platform, style_id = self._publication_settings(task_id)
        if task_id in self._task_states:
            task_state = self._task_states[task_id]
            reference_image = task_state.get("cover_image")
            user_images = task_state.get("user_images")
            product_images = task_state.get("product_images")
            product_names = task_state.get("product_names")
            user_topic = task_state.get("user_topic", "")
            layout_mimic_mode = task_state.get("layout_mimic_mode", False)

        if reference_image is None:
            cover_path = os.path.join(task_dir, "0.png")
            if os.path.exists(cover_path):
                with open(cover_path, "rb") as f:
                    reference_image = compress_image(f.read(), max_size_kb=200)

        total = len(pages)
        success_count = 0
        failed_count = 0

        yield {
            "event": "retry_start",
            "data": {
                "total": total,
                "message": f"开始重试 {total} 张失败的图片"
            }
        }

        try:
            self._ensure_storage_available(task_id)
        except OSError as error:
            message = self._storage_error_message()
            logger.error("批量重试存储预检失败: task=%s, error=%s", task_id, error)
            for page in pages:
                yield {
                    "event": "error",
                    "data": {
                        "index": page["index"],
                        "status": "error",
                        "message": message,
                        "retryable": True,
                    },
                }
            yield {
                "event": "retry_finish",
                "data": {
                    "success": False,
                    "total": total,
                    "completed": 0,
                    "failed": total,
                },
            }
            return

        # 从任务状态中获取完整大纲
        full_outline = ""
        if task_id in self._task_states:
            full_outline = self._task_states[task_id].get("full_outline", "")
        total_count = None
        if task_id in self._task_states:
            total_count = len(self._task_states[task_id].get("pages", []))
        if record_id:
            record = self.history_service.get_record(record_id)
            if record:
                total_count = total_count or len(record.get("outline", {}).get("pages", []))

        def handle_result(page: Dict, result: Tuple[int, bool, Optional[str], Optional[str]]):
            nonlocal success_count, failed_count
            index, success, filename, error = result
            if success:
                from backend.style_profiles import is_glumoo_style
                if platform != "dual" and is_glumoo_style(style_id) and page.get("type") != "cover":
                    from backend.services.glumoo_postprocess import render_body_text
                    image_path = os.path.join(task_dir, filename)
                    if index == 0:
                        shutil.copyfile(image_path, os.path.join(task_dir, "_cover_source.png"))
                    render_body_text(image_path, page.get("content", ""), platform)
                    with open(image_path, "rb") as rendered_body:
                        self._save_image(rendered_body.read(), filename, task_dir)
                success_count += 1
                if task_id in self._task_states:
                    self._task_states[task_id]["generated"][index] = filename
                    if index in self._task_states[task_id]["failed"]:
                        del self._task_states[task_id]["failed"][index]
                return {
                    "event": "complete",
                    "data": {
                        "index": index,
                        "status": "done",
                        "image_url": f"/api/images/{task_id}/{filename}"
                    }
                }

            failed_count += 1
            return {
                "event": "error",
                "data": {
                    "index": index,
                    "status": "error",
                    "message": error,
                    "retryable": True
                }
            }

        from backend.style_profiles import is_glumoo_style
        glumoo_cover_pages = (
            [page for page in pages if page.get("type") == "cover"]
            if is_glumoo_style(style_id) or (Path(task_dir) / "_cover_source.png").is_file() else []
        )
        retry_pages = [page for page in pages if page not in glumoo_cover_pages]

        if self.worker_count > 1 and platform != "dual":
            with ThreadPoolExecutor(max_workers=self.worker_count) as executor:
                future_to_page = {
                    executor.submit(
                        self._generate_single_image,
                        page,
                        task_id,
                        reference_image,
                        0,
                        full_outline,
                        user_images,
                        user_topic,
                        record_id,
                        total_count,
                        layout_mimic_mode,
                        platform,
                        style_id,
                        product_images,
                        product_names,
                    ): page
                    for page in retry_pages
                }

                for future in as_completed(future_to_page):
                    page = future_to_page[future]
                    try:
                        yield handle_result(page, future.result())
                    except Exception as e:
                        failed_count += 1
                        yield {
                            "event": "error",
                            "data": {
                                "index": page["index"],
                                "status": "error",
                                "message": str(e),
                                "retryable": True
                            }
                        }
        else:
            for page in retry_pages:
                result = self._generate_single_image(
                    page,
                    task_id,
                    reference_image,
                    0,
                    full_outline,
                    user_images,
                    user_topic,
                    record_id,
                    total_count,
                    layout_mimic_mode,
                    platform,
                    style_id,
                    product_images,
                    product_names,
                )
                yield handle_result(page, result)

        # Glumoo covers are always rebuilt from an accepted body image. This keeps
        # retries aligned with the SOP and avoids an unrelated seventh generation.
        for page in glumoo_cover_pages:
            result = self._derive_glumoo_cover(
                task_id, page, user_topic, record_id, total_count
            )
            yield handle_result(page, result)

        yield {
            "event": "retry_finish",
            "data": {
                "success": failed_count == 0,
                "total": total,
                "completed": success_count,
                "failed": failed_count
            }
        }

    def regenerate_image(
        self,
        task_id: str,
        page: Dict,
        use_reference: bool = True,
        full_outline: str = "",
        user_topic: str = "",
        record_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        重新生成图片（用户手动触发，即使成功的也可以重新生成）

        Args:
            task_id: 任务ID
            page: 页面数据
            use_reference: 是否使用封面作为参考
            full_outline: 完整大纲文本
            user_topic: 用户原始输入

        Returns:
            生成结果
        """
        return self.retry_single_image(
            task_id, page, use_reference,
            full_outline=full_outline,
            user_topic=user_topic,
            record_id=record_id
        )

    def get_image_path(self, task_id: str, filename: str) -> str:
        """
        获取图片完整路径

        Args:
            task_id: 任务ID
            filename: 文件名

        Returns:
            完整路径
        """
        task_dir = os.path.join(self.history_root_dir, task_id)
        return os.path.join(task_dir, filename)

    def get_task_state(self, task_id: str) -> Optional[Dict]:
        """获取任务状态"""
        return self._task_states.get(task_id)

    def cleanup_task(self, task_id: str):
        """清理任务状态（释放内存）"""
        if task_id in self._task_states:
            del self._task_states[task_id]


# 全局服务实例
_service_instance = None

def get_image_service() -> ImageService:
    """获取全局图片生成服务实例"""
    global _service_instance
    if _service_instance is None:
        _service_instance = ImageService()
    return _service_instance

def reset_image_service():
    """重置全局服务实例（配置更新后调用）"""
    global _service_instance
    _service_instance = None


_dual_instance = None
_dual_lock = threading.Lock()


def dual_service(task_id):
    """Keep provider, concurrency and retries separate from legacy jobs."""
    from backend.services.dual import reload_inputs
    global _dual_instance
    if task_id != "task_dual_" + str(uuid.UUID(task_id.removeprefix("task_dual_"))):
        raise ValueError("双平台任务编号无效。")
    with _dual_lock:
        if _dual_instance is None:
            if not os.getenv("CANGYUAN_IMAGE_API_KEY"):
                raise ValueError("双平台生图服务未配置。")
            instance = ImageService("cangyuan_gpt_image")
            instance.history_root_dir = instance.history_service.history_dir
            config = instance.provider_config
            if (config.get("model") != "gpt-image-2.6-sunburst-2k" or config.get("model_order")
                    or config.get("base_url") != "https://direct-api.cangyuansuanli.cn/v1"):
                raise ValueError("请检查双平台 沧元 gpt-image-2.6-sunburst-2k 配置。")
            _dual_instance = instance
        folder = Path(_dual_instance._get_task_dir(task_id))
        if task_id not in _dual_instance._task_states and (folder / "inputs/job.json").is_file():
            _dual_instance._task_states[task_id] = reload_inputs(folder)
        return _dual_instance
