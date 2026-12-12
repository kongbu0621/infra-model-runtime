# JSON 输出与原生工具调用

使用 [R2 串行调用](R2_CONTRACT.md) 或 [R3 宿主接入](R3_HOSTED_CONTRACT.md) 时，先确定应用需要哪种交付。

| 应用需要 | 当前能力 |
| --- | --- |
| 程序选定输入，模型返回结构化建议 | 支持有限的非流式 JSON 对象。宿主还要校验业务字段和权限 |
| 模型从一组工具中选择操作，宿主回传对应结果，模型继续回答 | 当前适配器没有这套协议。宿主接入和内容确认也不会增加工具能力 |

[请求构造](../src/infra_model_runtime/protocol.py#L60-L82)在 Responses 中固定 `tools=[]`，在 Chat Completions 中不声明工具。[响应解释](../src/infra_model_runtime/protocol.py#L125-L193)分别判断远端是否终结、输出是否可交付和用量是否已知。含工具名称的普通 JSON 仍是数据，不能据此执行操作。

## 离线复核

从仓库根目录用项目解释器执行下段代码。它仅在内存构造响应，先核实所加载的模块来自当前源码，再分别检查终结、分类、输出和用量。示例使用内部函数，应用仍使用公共接口。

```python
import json
import sys
from pathlib import Path

src = Path("src").resolve(strict=True)
sys.path.insert(0, str(src))
from infra_model_runtime import protocol

if Path(protocol.__file__).resolve() != src / "infra_model_runtime/protocol.py":
    raise RuntimeError("Expected the source checkout")

def check(adapter, case, body, code, *, complete=True, usage="missing"):
    raw = json.dumps(dict(id="test-id", model="test-model", **body)).encode()
    r = protocol.interpret(adapter, 200, raw, complete)
    want = ("terminal" if complete else "unknown", code,
            "{}" if code == "OK" else None, usage)
    got = (r["remote_state"], r["code"], r["output_text"], r["usage"]["status"])
    if got != want:
        raise RuntimeError((adapter, case, want, got))
    print(adapter, case, got)

fn = dict(name="lookup", arguments="{}")
msg = dict(type="message", role="assistant", status="completed",
           content=[dict(type="output_text", text="{}")])
call = dict(type="function_call", call_id="call_1", **fn)
tool = dict(type="function", id="call_1", function=fn)
for case in ("json", "tool", "mixed", "partial"):
    plain = case in ("json", "partial")
    outputs = [msg] if plain else ([call] if case == "tool" else [msg, call])
    resp = dict(object="response", status="completed", output=outputs)
    message = dict(role="assistant", content=None if case == "tool" else "{}")
    if not plain:
        message["tool_calls"] = [tool]
    finish = "tool_calls" if case == "tool" else "stop"
    chat = dict(object="chat.completion", choices=[
        dict(index=0, message=message, finish_reason=finish)])
    if case == "mixed":
        resp["usage"] = dict(input_tokens=1, output_tokens=2, total_tokens=3)
        chat["usage"] = dict(prompt_tokens=1, completion_tokens=2, total_tokens=3)
    expected = dict(json="OK", tool="OUTPUT_INVALID", mixed="OUTPUT_INVALID",
                    partial="OUTCOME_UNKNOWN")[case]
    for adapter, data in [("openai_responses", resp), ("openai_chat", chat)]:
        check(adapter, case, data, expected, complete=case != "partial",
              usage="known" if case == "mixed" else "missing")
```

2026-12-12 在源码 `d2612483272dc77a048835609dbd5ce30b760df4` 上复核。表中四行各覆盖两种协议。只模拟 HTTP 200 的分类，不执行工具或调用服务。

| 合成条件 | 远端状态与分类 | 交付与用量 |
| --- | --- | --- |
| 完整普通对象 | `terminal / OK` | 输出 `{}`，用量缺失 |
| 只有原生工具调用 | `terminal / OUTPUT_INVALID` | 无输出，用量缺失 |
| 合法对象与工具调用同现，Chat 仍标记 `stop` | `terminal / OUTPUT_INVALID` | 不交付其中的对象。保留已知用量 |
| 同一普通响应的字节可解析，但捕获标记为不完整 | `unknown / OUTCOME_UNKNOWN` | 无输出，不推定终结或零成本 |

只有工具调用的反例也缺少正常答案，单独使用它无法证明实现检查了两者混合的情况。示例用显式异常报告偏差，在 Python 优化模式下也生效。实际请求构造和输入上限另见[协议测试](../tests/test_r2_protocol.py)。

## 如果消费者需要原生工具调用

下列为未来接入的候选检查项，尚未实现或验收。当前 JSON 合同保持不变。

1. 明确声明协议能力和版本。工具名、参数结构和数量均有界。能力不符时在发放前说明缺口。
2. 单独验证普通回答、工具选择、参数校验、按调用 ID 回传结果及最终回答。错误、重复或不匹配的 ID 不能触发重复执行。
3. 宿主负责允许使用哪些工具及其执行授权。Runtime 保留逐次模型调用的身份、用量和终结事实。多轮均计入原任务预算，并检查取消和期限。
4. 模型调用或工具执行的结果未知时，分别按原身份核对。用中断和重复回执验证恢复，不能因收到工具请求就把工具记为执行成功。
