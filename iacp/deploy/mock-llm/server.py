"""最小 OpenAI 兼容服务：/v1/chat/completions + /healthz + /v1/models + /stats。

离线演示夹具（docker-compose.yml 的 mock-llm 服务挂载本文件），不是生产依赖：
内置 5 个 Agent 的 model 配成 mock-chat、base_url 指向 http://iacp-mock-llm:8000/v1，
答辩/断网环境不依赖厂商 API Key 也能走通「意图解析 → 派单 → 执行 → 回写」全链路。
按提示词关键词返回合法意图 JSON / 提纲 / 正文 / 审查意见 / 方案，usage 固定 32+32。
正式接入厂商模型后在前端「智能体」页改模型与 Base URL，本容器可直接停掉。
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = os.environ.get("MOCK_MODEL", "mock-chat")

# 调用计数不是给业务看的，是给端到端验证用的：CrewAI 四阶段各发一次
# chat/completions，探针在 start 前后读这个差值，就能把"链路真的执行了"
# 从日志文案变成可断言的数字。
_counter_lock = threading.Lock()
_call_count = 0

OUTLINE = """# 验证文档提纲
## 1. 背景
## 2. 设计
## 3. 结论
"""

BODY = """# 验证文档

## 1. 背景
本文档由 CrewAI 四阶段流水线生成：提纲 → 正文 → 审查 → 修订。
它存在的意义不是内容好看，而是证明这条链路真的在跑：每一次阶段切换
都是一次真实的 chat/completions 往返。

## 2. 设计
提纲阶段产出章节骨架，正文阶段按骨架填充，审查阶段给出修改意见，
修订阶段合并意见输出最终 Markdown。

## 3. 失败时的表现
模型不可达、令牌过期或代理拒绝，都会表现为流水线回退到单轮生成，
编排器侧只能看到"产出变短"，因此阶段日志必须留痕。

## 4. 结论
链路可用。
"""

REVIEW = "审查结论：结构与完整性满足要求，无阻塞问题。APPROVED"

PLAN = """阶段一：确认输入与环境
阶段二：执行核心步骤
阶段三：校验产物并归档
APPROVED"""

# 意图解析分支：编排器端到端验证需要真实走通 parse_intent（它会 json.loads
# 模型输出），只回散文会让意图永远落在 failed。这里给一份**单节点 doc_agent**
# 的合法规划，让 DAG 只有一条文档子任务 —— 被测的是"建单→派单→执行→回写"，
# 不是模型规划得多好。
INTENT_JSON = (
    '{"intent_type":"doc_generation",'
    '"target_description":"为平台文档生成接口写一份说明文档",'
    '"requirements":["说明接口输入输出","面向接口调用方"],'
    '"constraints":{"language":"markdown","framework":""},'
    '"project_spec":{"language":"markdown","framework":"",'
    '"entry_points":["docs/api.md"],"file_tree":["docs/api.md"]},'
    '"subtasks":[{"node_id":"1","agent_type":"doc_agent",'
    '"description":"编写 /api/v1/pro/documents/generate 接口说明文档",'
    '"dependencies":[],"files":["docs/api.md"]}],'
    '"confidence":0.93,'
    '"semantic_context":{"domain":"api_design",'
    '"terms":{"IACP":"智能体协作平台"},"constraints":[],"confidence":0.9}}'
)


def _compose(text: str) -> str:
    t = text or ""
    # 必须排在最前：意图提示词里同时含有"文档""审查"等词，先匹配会被抢走
    if "意图解析引擎" in t:
        return INTENT_JSON
    # 四阶段流水线的提示词互相包含关键词，分支顺序决定它是不是在"演"：
    #   阶段4 修订 → 描述里带"审查意见"，必须先于审查判定；
    #   阶段3 审查 → 只带"审查"；
    #   阶段1 提纲 → 只带"提纲"；
    #   阶段2 正文 → 同时带"提纲"（上一阶段产物）与"正文"。
    # 之前"提纲"排第一，阶段 2/3/4 的提示词里都嵌着上一步的提纲，
    # 于是四个阶段全返回提纲，最终文档只有 35 字符——链路是真的，
    # 但产物短到平台自己的质量校验都判它不合格。
    if "修订" in t:
        return BODY
    if "审查" in t:
        return REVIEW
    if "提纲" in t and "正文" not in t:
        return OUTLINE
    if "正文" in t or "文档" in t:
        return BODY
    if "方案" in t or "规划" in t or "拆解" in t:
        return PLAN
    return "OK"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print("[mock-llm] " + (fmt % args), flush=True)

    def _send(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.rstrip("/") == "/stats":
            with _counter_lock:
                n = _call_count
            self._send(200, {"chat_completions": n})
            return
        if self.path.rstrip("/") in ("/healthz", "/v1/models"):
            if self.path.rstrip("/") == "/v1/models":
                self._send(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
            else:
                self._send(200, {"status": "ok"})
            return
        self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            body = {}
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send(404, {"error": {"message": "not found"}})
            return
        global _call_count
        with _counter_lock:
            _call_count += 1
        parts = []
        for msg in body.get("messages") or []:
            content = msg.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                parts.extend(
                    blk.get("text", "") for blk in content if isinstance(blk, dict)
                )
        text = _compose("\n".join(parts))
        self._send(
            200,
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": 0,
                "model": body.get("model") or MODEL,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 32,
                    "completion_tokens": 32,
                    "total_tokens": 64,
                },
            },
        )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()