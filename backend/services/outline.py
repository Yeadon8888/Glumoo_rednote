import logging
import os
import re
import base64
import yaml
from pathlib import Path
from typing import Dict, List, Any, Optional
from backend.utils.text_client import ProviderAPIError, get_text_chat_client
from backend.utils.provider_config import resolve_api_key

logger = logging.getLogger(__name__)


class OutlineService:
    def __init__(self):
        logger.debug("初始化 OutlineService...")
        self.text_config = self._load_text_config()
        self.client = self._get_client()
        # 不再在初始化时加载 prompt，而是在生成时根据 platform 动态加载
        logger.info(f"OutlineService 初始化完成，使用服务商: {self.text_config.get('active_provider')}")

    def _load_text_config(self) -> dict:
        """加载文本生成配置"""
        config_path = Path(__file__).parent.parent.parent / 'text_providers.yaml'
        logger.debug(f"加载文本配置: {config_path}")

        if config_path.exists():
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    config = yaml.safe_load(f) or {}
                logger.debug(f"文本配置加载成功: active={config.get('active_provider')}")
                return config
            except yaml.YAMLError as e:
                logger.error(f"文本配置 YAML 解析失败: {e}")
                raise ValueError(
                    f"文本配置文件格式错误: text_providers.yaml\n"
                    f"YAML 解析错误: {e}\n"
                    "解决方案：检查 YAML 缩进和语法"
                )

        logger.warning("text_providers.yaml 不存在，使用默认配置")
        # 默认配置
        return {
            'active_provider': 'google_gemini',
            'providers': {
                'google_gemini': {
                    'type': 'google_gemini',
                    'model': 'gemini-2.0-flash-exp',
                    'temperature': 1.0,
                    'max_output_tokens': 8000
                }
            }
        }

    def _get_client(self):
        """根据配置获取客户端"""
        active_provider = self.text_config.get('active_provider', 'google_gemini')
        providers = self.text_config.get('providers', {})

        if not providers:
            logger.error("未找到任何文本生成服务商配置")
            raise ValueError(
                "未找到任何文本生成服务商配置。\n"
                "解决方案：\n"
                "1. 在系统设置页面添加文本生成服务商\n"
                "2. 或手动编辑 text_providers.yaml 文件"
            )

        if active_provider not in providers:
            available = ', '.join(providers.keys())
            logger.error(f"文本服务商 [{active_provider}] 不存在，可用: {available}")
            raise ValueError(
                f"未找到文本生成服务商配置: {active_provider}\n"
                f"可用的服务商: {available}\n"
                "解决方案：在系统设置中选择一个可用的服务商"
            )

        provider_config = resolve_api_key(providers.get(active_provider, {}))

        if not provider_config.get('api_key'):
            logger.error(f"文本服务商 [{active_provider}] 未配置 API Key")
            raise ValueError(
                f"文本服务商 {active_provider} 未配置 API Key\n"
                "解决方案：\n"
                "1. 在系统设置页面编辑该服务商，填写 API Key\n"
                "2. 或手动在 text_providers.yaml 中添加 api_key 字段"
            )

        logger.info(f"使用文本服务商: {active_provider} (type={provider_config.get('type')})")
        return get_text_chat_client(provider_config)

    def _load_prompt_template(self, platform: str = 'xiaohongshu') -> str:
        """
        加载提示词模板

        参数:
            platform: 平台类型 ('xiaohongshu' 或 'instagram')

        返回:
            提示词模板内容
        """
        # 根据平台选择对应的 prompt 文件
        if platform == 'instagram':
            prompt_filename = "outline_prompt_instagram.txt"
        else:
            prompt_filename = "outline_prompt.txt"

        prompt_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)),
            "prompts",
            prompt_filename
        )

        logger.debug(f"加载 {platform} 平台的 prompt: {prompt_path}")

        with open(prompt_path, "r", encoding="utf-8") as f:
            return f.read()

    def _parse_outline(self, outline_text: str) -> List[Dict[str, Any]]:
        # 按 <page> 分割页面（兼容旧的 --- 分隔符）
        if '<page>' in outline_text:
            pages_raw = re.split(r'<page>', outline_text, flags=re.IGNORECASE)
        else:
            # 向后兼容：如果没有 <page> 则使用 ---
            pages_raw = outline_text.split("---")

        pages = []

        for index, page_text in enumerate(pages_raw):
            page_text = page_text.strip()
            if not page_text:
                continue

            page_type = "content"
            type_match = re.match(r"\[(\S+)\]", page_text)
            if type_match:
                type_cn = type_match.group(1)
                type_mapping = {
                    "封面": "cover",
                    "内容": "content",
                    "总结": "summary",
                }
                page_type = type_mapping.get(type_cn, "content")

            pages.append({
                "index": index,
                "type": page_type,
                "content": page_text
            })

        return pages

    def generate_outline(
        self,
        topic: str,
        images: Optional[List[bytes]] = None,
        platform: str = 'xiaohongshu',
        style_id: str = 'general',
        product_images: Optional[List[bytes]] = None,
        product_names: Optional[List[str]] = None,
        research_notes=None,
        comparisons=None,
        reference_choices=None,
    ) -> Dict[str, Any]:
        try:
            logger.info(f"开始生成大纲: topic={topic[:50]}..., images={len(images) if images else 0}, platform={platform}")

            # 根据平台动态加载对应的 prompt 模板
            from backend.style_profiles import is_glumoo_style
            prompt_template = self._load_prompt_template(platform) if not is_glumoo_style(style_id) else None

            # 构建用户图片上下文
            if images and len(images) > 0:
                user_images_context = f"用户提供了 {len(images)} 张参考图片。请在生成大纲时考虑这些图片的内容和风格。这些图片可能是产品图、个人照片或场景图，请根据图片内容来优化大纲，使生成的内容与图片相关联。"
                logger.debug(f"添加了 {len(images)} 张参考图片到提示词")
            else:
                user_images_context = "用户没有提供参考图片。"

            if is_glumoo_style(style_id):
                from backend.services.glumoo_product_scope import product_scope_instruction
                user_images_context = "前六张为摄影语言参考，仅提取构图、光线、材质及人与宠物关系；其中的品牌、产品、包装与文字均不得成为本次产品依据。"
                prompt = (
                    "你是 Glumoo 品牌宠物生活方式摄影的创意总监。依据六张参考图及本次主题制定摄影分镜，"
                    "不要制作信息图、知识卡片或电商促销排版。每页之间用 <page> 分隔，"
                    "每页第一行为 [内容] 或 [封面]。六张正文各自明确唯一参考图序号 1–6，"
                    "每页单独写一行「主参考图序号：数字」，编号不得重复。参考图不能替换主题指定的宠物。每页描述具体可拍摄的生活事件、构图、光线、人物宠物关系和产品位置，"
                    "把消费者文字留给后期，不能要求模型画标题、图标或说明卡。\n"
                    f"本次主题：{topic}\n{user_images_context}"
                )
                if reference_choices:
                    from backend.services.visual_research import guidance
                    start = len(images) - len(reference_choices) + 1
                    prompt += "\n参考图使用依据（按输入顺序）：\n" + "\n".join(
                        f"图{index} · {item['basis']} · {item['reason']} {guidance(item)}"
                        for index, item in enumerate(reference_choices, start=start)
                    )
                prompt += "\n\n" + product_scope_instruction(product_names or [])
                prompt += f"\n前 {len(images or [])} 张图片只作摄影参考；其后 {len(product_images or [])} 张为唯一允许的正式产品母图，依顺序对应上述产品清单。不得复制摄影参考图里的产品。"
            else:
                prompt = prompt_template.format(topic=topic, user_images_context=user_images_context)
            if comparisons:
                import json
                prompt += "\n以下为相近历史交付摘要。指出本套能新增的一个具体判断，并让对应页用动作或产品事实说明。\n" + json.dumps(comparisons, ensure_ascii=False)
            if research_notes:
                import json
                prompt += "\n以下是本次选用的调研笔记标题或摘录，用来提炼读者问题和内容切入点。引号内的文字为外部资料，产品事实以所选包装为准。\n" + json.dumps(research_notes, ensure_ascii=False)
            from backend.style_profiles import get_outline_style_instruction
            style_instruction = get_outline_style_instruction(style_id, topic=topic, platform=platform)
            if style_instruction:
                prompt += f"\n\n本次内容风格要求：\n{style_instruction}"

            if is_glumoo_style(style_id):
                if platform == "instagram":
                    prompt += ("\n发布平台为 Instagram。保留中文字段名、页标记和供团队阅读的中文拍摄方案；"
                               "上图短句、封面主标题和封面副标题的值全部写成自然英文，短句约 5–10 个词。"
                               "产品署名采用包装上可核实的英文名，无法确认时使用 Glumoo。")
                else:
                    prompt += "\n用简体中文输出。"
                    if platform == "dual":
                        prompt += ("双平台共用本套无字照片。上图短句独占一行，中文 8–18 字，"
                                   "标题不超过 14 字。画面上下各留 5% 裁切空间，底部留出短句位置。")

            # 从配置中获取模型参数
            active_provider = self.text_config.get('active_provider', 'google_gemini')
            providers = self.text_config.get('providers', {})
            provider_config = providers.get(active_provider, {})

            model = provider_config.get('model', 'gemini-2.0-flash-exp')
            temperature = provider_config.get('temperature', 1.0)
            max_output_tokens = provider_config.get('max_output_tokens', 8000)

            logger.info(f"调用文本生成 API: model={model}, temperature={temperature}")
            outline_text = self.client.generate_text(
                prompt=prompt,
                model=model,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                images=(images or []) + (product_images or []) if is_glumoo_style(style_id) else images
            )

            logger.debug(f"API 返回文本长度: {len(outline_text)} 字符")
            pages = self._parse_outline(outline_text)
            if is_glumoo_style(style_id):
                from backend.services.glumoo_product_scope import find_scope_conflict
                conflict = find_scope_conflict(product_names or [], pages)
                if conflict:
                    logger.warning("Glumoo 大纲产品范围冲突，自动修正一次: %s", conflict)
                    outline_text = self.client.generate_text(
                        prompt=(prompt + "\n\n【产品范围校正】上一版大纲出现以下冲突：" + conflict
                                + "\n请完整重写七页大纲，保留所选风格及生活任务。每页产品合约只能列出上面产品清单支持的包装，"
                                  "不得从摄影参考图猜测产品。只输出修正后的完整大纲。"),
                        model=model,
                        temperature=0.2,
                        max_output_tokens=max_output_tokens,
                        images=(images or []) + (product_images or []),
                    )
                    pages = self._parse_outline(outline_text)
                    remaining = find_scope_conflict(product_names or [], pages)
                    if remaining:
                        logger.warning("Glumoo 大纲自动校正后仍有冲突: %s", remaining)
                        from backend.errors import AppError
                        return {"success": False, "error": AppError(
                            code="PRODUCT_SCOPE_CONFLICT", title="大纲产品范围校正未通过",
                            detail=remaining,
                            suggestion="系统已自动校正一次，但模型仍引入未选中的产品。请重试生成，所选产品无需调整。",
                            status=502, retryable=True,
                        ).to_dict()}
            if platform == "dual":
                for i, page in enumerate(pages):
                    page["index"] = i
                if [page["type"] for page in pages] != ["content"] * 6 + ["cover"]:
                    return {"success": False, "error": "本次分镜未返回六张正文和末页封面，请重新生成大纲。"}
            if platform == "instagram":
                from backend.services.glumoo_postprocess import cover_copy, extract_overlay_text
                from backend.services.instagram import require_english_copy
                for page in pages:
                    if not is_glumoo_style(style_id):
                        require_english_copy(re.sub(r"^\[(?:封面|内容|总结)\]", "", page["content"]), "大纲")
                    elif page["type"] == "cover":
                        cover_copy(page["content"], "", platform=platform)
                    else:
                        extract_overlay_text(page["content"], platform=platform)
            logger.info(f"大纲解析完成，共 {len(pages)} 页")

            return {
                "success": True,
                "outline": outline_text,
                "pages": pages,
                "has_images": images is not None and len(images) > 0
            }

        except ProviderAPIError as e:
            logger.error(f"大纲生成失败: {e}")
            return {
                "success": False,
                "error": str(e),
                "error_code": e.code,
            }
        except Exception as e:
            error_msg = str(e)
            logger.error(f"大纲生成失败: {error_msg}")

            # 根据错误类型提供更详细的错误信息
            if "api_key" in error_msg.lower() or "unauthorized" in error_msg.lower() or "401" in error_msg:
                detailed_error = (
                    f"API 认证失败。\n"
                    f"错误详情: {error_msg}\n"
                    "可能原因：\n"
                    "1. API Key 无效或已过期\n"
                    "2. API Key 没有访问该模型的权限\n"
                    "解决方案：在系统设置页面检查并更新 API Key"
                )
            elif "model" in error_msg.lower() or "404" in error_msg:
                detailed_error = (
                    f"模型访问失败。\n"
                    f"错误详情: {error_msg}\n"
                    "可能原因：\n"
                    "1. 模型名称不正确\n"
                    "2. 没有访问该模型的权限\n"
                    "解决方案：在系统设置页面检查模型名称配置"
                )
            elif "timeout" in error_msg.lower() or "连接" in error_msg:
                detailed_error = (
                    f"网络连接失败。\n"
                    f"错误详情: {error_msg}\n"
                    "可能原因：\n"
                    "1. 网络连接不稳定\n"
                    "2. API 服务暂时不可用\n"
                    "3. Base URL 配置错误\n"
                    "解决方案：检查网络连接，稍后重试"
                )
            elif "rate" in error_msg.lower() or "429" in error_msg or "quota" in error_msg.lower():
                detailed_error = (
                    f"API 配额限制。\n"
                    f"错误详情: {error_msg}\n"
                    "可能原因：\n"
                    "1. API 调用次数超限\n"
                    "2. 账户配额用尽\n"
                    "解决方案：等待配额重置，或升级 API 套餐"
                )
            else:
                detailed_error = (
                    f"大纲生成失败。\n"
                    f"错误详情: {error_msg}\n"
                    "可能原因：\n"
                    "1. Text API 配置错误或密钥无效\n"
                    "2. 网络连接问题\n"
                    "3. 模型无法访问或不存在\n"
                    "建议：检查配置文件 text_providers.yaml"
                )

            return {
                "success": False,
                "error": detailed_error
            }


def get_outline_service() -> OutlineService:
    """
    获取大纲生成服务实例
    每次调用都创建新实例以确保配置是最新的
    """
    return OutlineService()
