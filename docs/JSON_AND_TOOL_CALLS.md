# JSON 输出与原生工具调用

使用 [R2 串行调用](R2_CONTRACT.md) 或 [R3 宿主接入](R3_HOSTED_CONTRACT.md) 时，先确定应用需要哪种交付。

| 应用需要 | 当前能力 |
| --- | --- |
| 程序选定输入，模型返回结构化建议 | 支持有限的非流式 JSON 对象。宿主还要校验业务字段和权限 |
| 模型从一组工具中选择操作，宿主回传对应结果，模型继续回答 | 当前适配器没有这套协议。宿主接入和内容确认也不会增加工具能力 |

[请求构造](../src/infra_model_runtime/protocol.py#L60-L82)在 Responses 中固定 `tools=[]`，在 Chat Completions 中不声明工具。[响应解释](../src/infra_model_runtime/protocol.py#L125-L193)分别判断远端是否终结、输出是否可交付和用量是否已知。含工具名称的普通 JSON 仍是数据，不能据此执行操作。

## 离线复核

在源码根目录用本项目解释器执行以下 Python 片段。它只调用内部分类函数，输入为合成的完整 HTTP 200 响应，不使用凭据或网络。该函数用于复核源码行为，应用仍应使用公共接口。

```python
import json
import sys
sys.path.insert(0, "src")
from infra_model_runtime.protocol import interpret

def check(adapter, payload, expected):
    raw = json.dumps(dict(id="test-id", model="test-model", **payload)).encode()
    result = interpret(adapter, 200, raw, True)
    assert (result["remote_state"], result["code"]) == ("terminal", expected)
    assert result["output_text"] == ("{}" if expected == "OK" else None)
    print(adapter, result["remote_state"], result["code"])

for tool in (False, True):
    expected = "OUTPUT_INVALID" if tool else "OK"
    fn = dict(name="lookup", arguments="{}")
    item = (dict(type="function_call", call_id="call_1", **fn) if tool else
            dict(type="message", role="assistant", status="completed",
                 content=[dict(type="output_text", text="{}")]))
    check("openai_responses", dict(object="response", status="completed",
                                   output=[item]), expected)
    message = dict(role="assistant", content=None if tool else "{}")
    if tool:
        message["tool_calls"] = [dict(type="function", id="call_1", function=fn)]
    choice = dict(index=0, message=message, finish_reason="tool_calls" if tool else "stop")
    check("openai_chat", dict(object="chat.completion", choices=[choice]), expected)
```

2026-12-12 在源码 `d2612483272dc77a048835609dbd5ce30b760df4` 上，两组普通对象均为 `terminal / OK`，两组原生调用均为 `terminal / OUTPUT_INVALID`。这里的终结只针对这次模拟响应。样例未提供用量，不能推定零成本，也未验证任何服务、安装包或框架。

## 如果消费者需要原生工具调用

下列为未来接入的候选检查项，尚未实现或验收。当前 JSON 合同保持不变。

1. 明确声明协议能力和版本。工具名、参数结构和数量均有界。能力不符时在发放前说明缺口。
2. 单独验证普通回答、工具选择、参数校验、按调用 ID 回传结果及最终回答。错误、重复或不匹配的 ID 不能触发重复执行。
3. 宿主负责允许使用哪些工具及其执行授权。Runtime 保留逐次模型调用的身份、用量和终结事实。多轮均计入原任务预算，并检查取消和期限。
4. 模型调用或工具执行的结果未知时，分别按原身份核对。用中断和重复回执验证恢复，不能因收到工具请求就把工具记为执行成功。
