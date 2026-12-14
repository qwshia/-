"""RAG 历史记忆向量管理模块"""
import os
import uuid
import asyncio
from datetime import datetime
import chromadb

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

try:
    from langchain_huggingface import HuggingFaceEmbeddings
except Exception:
    from langchain_community.embeddings import HuggingFaceEmbeddings

# === 新增适配器：包装 LangChain 的 Embeddings，兼容 ChromaDB 新版本 ===
class ChromaEmbeddingAdapter:
    def __init__(self, model_name):
        self._model = HuggingFaceEmbeddings(
            model_name=model_name,
            model_kwargs={"device": "cpu", "local_files_only": True},
            encode_kwargs={"normalize_embeddings": True},
        )

    def name(self) -> str:
        # ChromaDB 强校验的方法
        return "custom_huggingface_embedding"

    def __call__(self, input):
        # ChromaDB 实际调用生成向量的方法
        return self._model.embed_documents(input)

    def embed_query(self, input):
        if isinstance(input, list):
            return self._model.embed_documents(input)
        return self._model.embed_query(input)

# === 使用适配器初始化 ===
DB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chroma_game_memory")
os.makedirs(DB_DIR, exist_ok=True)

embedding_adapter = ChromaEmbeddingAdapter("BAAI/bge-small-zh-v1.5")

client = chromadb.PersistentClient(path=DB_DIR)

npc_dialogs = client.get_or_create_collection(
    name="npc_dialogs",
    embedding_function=embedding_adapter
)
script_summaries = client.get_or_create_collection(
    name="script_summaries",
    embedding_function=embedding_adapter
)

def add_npc_dialog(thread_id: str, npc_id: str, text: str, metadata: dict):
    """将对话写入向量库"""
    try:
        doc_id = str(uuid.uuid4())
        meta = {"thread_id": thread_id, "npc_id": npc_id, **metadata}
        npc_dialogs.add(documents=[text], metadatas=[meta], ids=[doc_id])
    except Exception as e:
        print(f"[RAG写入失败] {e}")

async def search_npc_dialog(thread_id: str, npc_id: str, query: str, top_k: int = 10) -> str:
    """检索该 NPC 相关的长期记忆（对话+动作，每条独立检索）。

    尽量使用语义检索（向量相似度），减少关键词过滤。
    一轮对话作为一次检索结果，动作类记忆也作为一次独立检索结果。
    按时间戳降序排列，确保最新内容优先被检索到。
    """
    if not isinstance(query, str):
        query = str(query)
    if not query.strip():
        return ""

    # 轻度清洗：仅去除标点和特殊符号，不做停用词过滤，保留语义
    import re
    query = re.sub(r"[^\w\u4e00-\u9fa5\s]", "", query).strip()
    if len(query) < 1:
        return ""

    def _query():
        return npc_dialogs.query(
            query_texts=[query],
            n_results=top_k * 3,
            where={"$and": [{"thread_id": thread_id}, {"npc_id": npc_id}]}
        )
    try:
        results = await asyncio.to_thread(_query)
        docs = results.get("documents", [[]])[0]
        metadatas = results.get("metadatas", [[]])[0]
        distances = results.get("distances", [[]])[0] if results.get("distances") else []
        if not docs:
            return ""

        # 组装：(文档, 距离, 时间戳)
        items = []
        for i, d in enumerate(docs):
            dist = distances[i] if distances and i < len(distances) else 999.0
            meta = metadatas[i] if metadatas and i < len(metadatas) else {}
            ts = str(meta.get("timestamp", "") or "")
            items.append((d, dist, ts))

        # 按距离升序（语义相似度优先），距离相近时按时间戳降序（最新优先）
        items.sort(key=lambda x: (x[1], _ts_sort_key(x[2])))

        # 取前 top_k 条
        selected = items[:top_k]
        return "\n".join([f"- {d}" for d, _, _ in selected])
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[RAG检索失败] {e}")
        return ""


def get_world_memory(thread_id: str, limit: int = 10) -> str:
    """按 thread_id 读取最近的世界流程记忆（script_summaries 字段），排除开局快照。"""
    if not thread_id:
        return ""
    try:
        res = script_summaries.get(where={"thread_id": thread_id})
        docs = res.get("documents", []) if isinstance(res, dict) else []
        if not docs:
            return ""
        if isinstance(docs[0], list):
            docs = docs[0]
        # 排除开局快照（以 "玩家要求：" 开头的摘要）
        filtered = [d for d in docs if not str(d).lstrip().startswith("玩家要求：")]
        if not filtered:
            return ""
        return "\n".join(str(d) for d in filtered[-limit:] if d)
    except Exception as e:
        print(f"[世界记忆读取失败] {e}")
        return ""
def _ts_sort_key(ts):
    """将 ISO 时间戳转为可比较的浮点数，用于排序。解析失败返回 0。"""
    if not ts:
        return 0.0
    try:
        from datetime import datetime
        return datetime.fromisoformat(ts).timestamp()
    except Exception:
        return 0.0


def add_script_summary(thread_id: str, task: str, summary: str):
    """将剧本摘要写入向量库"""
    try:
        doc_id = str(uuid.uuid4())
        meta = {"thread_id": thread_id, "task": task}
        script_summaries.add(documents=[summary], metadatas=[meta], ids=[doc_id])
    except Exception as e:
        print(f"[RAG剧本摘要写入失败] {e}")

async def search_script_summary(query: str, top_k: int = 1) -> str:
    """跨剧本检索相似摘要"""
    if not isinstance(query, str):
        query = str(query)
    def _query():
        return script_summaries.query(query_texts=[query], n_results=top_k)
    try:
        results = await asyncio.to_thread(_query)
        docs = results.get("documents", [[]])[0]
        return "\n".join(docs)
    except Exception:
        return ""


async def retrieve_npc_memory(thread_id: str, npc_id: str, query: str, top_k: int = 5) -> str:
    """统一检索 NPC 长期记忆（个人 L2 子集）。

    所有 NPC 节点（npc_worker、p2p_node、short_plan_node 等）均通过本接口
    检索长期记忆，参数统一，返回格式统一。RAG 只检索，不写入。
    """
    return await search_npc_dialog(thread_id, npc_id, query, top_k=top_k)


def get_recent_npc_memory(thread_id: str, npc_id: str, n: int = 10) -> str:
    """按时间截取 NPC 最近的长期记忆（对话/动作/观察/状态变化）。"""
    if not thread_id or not npc_id or n <= 0:
        return ""
    try:
        res = npc_dialogs.get(where={"$and": [{"thread_id": thread_id}, {"npc_id": npc_id}]})
    except Exception:
        return ""
    docs = res.get("documents", []) if isinstance(res, dict) else []
    metas = res.get("metadatas", []) if isinstance(res, dict) else []
    if docs and isinstance(docs[0], list):
        docs = docs[0]
        metas = metas[0] if (metas and isinstance(metas[0], list)) else metas
    items = []
    for i, d in enumerate(docs or []):
        meta = metas[i] if (isinstance(metas, list) and i < len(metas)) else {}
        if isinstance(meta, dict) and str(meta.get("npc_id", "")) not in ("", npc_id):
            continue
        ts = str((meta or {}).get("timestamp", "") or "")
        items.append((str(d), ts))
    items.sort(key=lambda x: _ts_sort_key(x[1]))
    selected = [d for d, _ in items[-n:]]
    return "\n".join(f"- {d}" for d in selected if str(d).strip())
