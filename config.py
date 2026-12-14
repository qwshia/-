"""Config layer."""
import os
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

try:
    import aiosqlite
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
    _SQLITE_OK = True
except Exception:
    _SQLITE_OK = False

# 统一配置读取
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")

# NPC 演员通道（OpenRouter 免费模型池，独立 API Key，需自行填写）
OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "在这里填写你的OpenRouter密钥")

# 模型分配
WORLD_MODEL = os.getenv("WORLD_MODEL", "qwen3.8-omni-flash")
JUDGE_MODEL = os.getenv("JUDGE_MODEL", "qwen4-max")
ACTOR_MODEL = os.getenv("ACTOR_MODEL", "qwen4-35b-a3b")

# NPC 演员候选池：仅保留可输出文本且非强制思考的 OpenRouter 免费模型
ACTOR_FALLBACK_MODELS = [
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "google/gemma-4-26b-a4b-it:free",
    "google/gemma-4-31b-it:free",
]

# 全局强制关闭深度思考
def _thinking_extra(model, base_url):
    # 所有 Qwen 模型均关闭深度思考，避免 JSON 任务延迟暴涨
    if "qwen" in str(model).lower():
        return {"enable_thinking": False, "thinking": {"type": "disabled"}}
    # OpenRouter 免费模型不统一支持 thinking 字段，保持默认
    if "openrouter" in str(base_url).lower():
        return {}
    # 其余国内文本模型默认关闭思考
    return {"thinking": {"type": "disabled"}, "enable_thinking": False}


# 1. 导演（世界生成，低温度保证 JSON 稳定）
world_llm = ChatOpenAI(
    model=WORLD_MODEL, api_key=LLM_API_KEY, base_url=LLM_BASE_URL,
    temperature=0.2, timeout=300, max_retries=3, max_tokens=8192,
    extra_body=_thinking_extra(WORLD_MODEL, LLM_BASE_URL),
    stream_usage=True,
)

# 2. 审查员（低温度保证线索提取客观）
judge_llm = ChatOpenAI(
    model=JUDGE_MODEL, api_key=LLM_API_KEY, base_url=LLM_BASE_URL,
    temperature=0.1, timeout=120, max_retries=3,
    extra_body=_thinking_extra(JUDGE_MODEL, LLM_BASE_URL),
    stream_usage=True,
)

# 3. 演员：OpenRouter 候选优先，国内模型兜底
def _make_actor_llm(model: str):
    return ChatOpenAI(
        model=model, api_key=LLM_API_KEY, base_url=LLM_BASE_URL,
        temperature=0.6, timeout=120, max_retries=3, max_tokens=1024,
        extra_body=_thinking_extra(model, LLM_BASE_URL),
        stream_usage=True,
    )

def _make_openrouter_actor_llm(model: str):
    return ChatOpenAI(
        model=model, api_key=OPENROUTER_API_KEY, base_url=OPENROUTER_BASE_URL,
        temperature=0.6, timeout=120, max_retries=1, max_tokens=1024,
        extra_body=_thinking_extra(model, OPENROUTER_BASE_URL),
        stream_usage=True,
    )

class _FallbackActor:
    def __init__(self, models):
        self.models = models

    async def ainvoke(self, messages):
        last_exc = None
        for m in self.models:
            try:
                r = await m.ainvoke(messages)
                content = r.content
                if isinstance(content, list):
                    content = "".join(
                        (c.get("text", "") if isinstance(c, dict) else str(c)) for c in content
                    )
                if isinstance(content, str) and content.strip():
                    return r
                last_exc = RuntimeError("empty actor response")
            except Exception as e:
                last_exc = e
                continue
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("no actor models configured")

    async def astream(self, messages):
        last_exc = None
        for m in self.models:
            try:
                yielded_text = False
                async for chunk in m.astream(messages):
                    content = chunk.content
                    if isinstance(content, list):
                        content = "".join(
                            (c.get("text", "") if isinstance(c, dict) else str(c)) for c in content
                        )
                    if isinstance(content, str) and content:
                        yielded_text = True
                    yield chunk
                if yielded_text:
                    return
                last_exc = RuntimeError("empty actor response")
            except Exception as e:
                last_exc = e
                continue
        if last_exc is not None:
            raise last_exc

actor_llm = _make_actor_llm(ACTOR_MODEL)