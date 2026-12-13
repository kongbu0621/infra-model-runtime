# JSON 输出与原生工具调用

使用 [R2 串行调用](R2_CONTRACT.md) 或 [R3 宿主接入](R3_HOSTED_CONTRACT.md) 时，先确定应用需要哪种交付。

| 应用需要 | 当前能力 |
| --- | --- |
| 程序选定输入，模型返回结构化建议 | 支持有限的非流式 JSON 对象。宿主还要校验业务字段和权限 |
| 模型从一组工具中选择操作，宿主回传对应结果，模型继续回答 | 当前适配器没有这套协议。宿主接入和内容确认也不会增加工具能力 |

[请求构造](../src/infra_model_runtime/protocol.py#L60-L82)在 Responses 中固定 `tools=[]`，在 Chat Completions 中不声明工具。[响应解释](../src/infra_model_runtime/protocol.py#L125-L193)分别判断远端是否终结、输出是否符合协议和用量是否已知。含工具名称的普通 JSON 仍是数据，不能据此执行操作。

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

def check(adapter, case, body, complete, code, text, expected_usage):
    envelope = dict(id="test-id", model="test-model", **body)
    if case in ("no_id", "mixed_no_id"):
        del envelope["id"]
    raw = json.dumps(envelope).encode()
    r = protocol.interpret(adapter, 200, raw, complete)
    u = r["usage"]
    counts = (u["input_tokens"], u["output_tokens"], u["total_tokens"])
    got = (r["remote_state"], r["code"], r["output_text"], u["status"], *counts)
    state = "unknown" if case in ("partial", "no_id", "mixed_no_id") else "terminal"
    want = (state, code, text, *expected_usage)
    if r["capture_complete"] is not complete or got != want or any(n is not None and type(n) is not int for n in counts):
        raise RuntimeError((adapter, case, want, got))
    print(adapter, case, got)

missing = ("missing", None, None, None)
known = ("known", 1, 2, 3)
invalid = ("invalid", 1, 2, 4)
named = '{"tool_calls":[]}'
fn = dict(name="lookup", arguments="{}")
call = dict(type="function_call", call_id="call_1", **fn)
tool = dict(type="function", id="call_1", function=fn)
embedded = json.dumps({"tool_calls": [tool]}, separators=(",", ":"))
# 预期值与输入独立列出。partial 使用与 valid 完全相同的响应字节。
cases = [
    ("json", True, "OK", "{}", missing),
    ("named", True, "OK", named, missing),
    ("embedded", True, "OK", embedded, known),
    ("embedded_mixed", True, "OUTPUT_INVALID", None, known),
    ("tool", True, "OUTPUT_INVALID", None, missing),
    ("mixed", True, "OUTPUT_INVALID", None, known),
    ("mixed_no_id", True, "OUTCOME_UNKNOWN", None, known),
    ("mixed_bad_total", True, "OUTPUT_INVALID", None, invalid),
    ("valid", True, "OK", "{}", known),
    ("partial", False, "OUTCOME_UNKNOWN", None, missing),
    ("bad_total", True, "OK", "{}", invalid),
    ("no_id", True, "OUTCOME_UNKNOWN", None, known),
    ("over", True, "OK", "{}", ("known", 1, 40, 41)),
]
for case, complete, code, text, expected_usage in cases:
    content = named if case == "named" else "{}"
    if case in ("embedded", "embedded_mixed"):
        content = embedded
    mixed = case in ("mixed", "embedded_mixed", "mixed_no_id", "mixed_bad_total")
    msg = dict(type="message", role="assistant", status="completed",
               content=[dict(type="output_text", text=content)])
    outputs = [call] if case == "tool" else [msg, call] if mixed else [msg]
    resp = dict(object="response", status="completed", output=outputs)
    message = dict(role="assistant", content=None if case == "tool" else content)
    if case == "tool" or mixed:
        message["tool_calls"] = [tool]
    finish = "tool_calls" if case == "tool" else "stop"
    chat = dict(object="chat.completion", choices=[
        dict(index=0, message=message, finish_reason=finish)])
    if mixed or case in ("embedded", "valid", "partial", "bad_total", "no_id", "over"):
        output = 40 if case == "over" else 2
        total = 4 if case in ("bad_total", "mixed_bad_total") else 1 + output
        resp["usage"] = dict(input_tokens=1, output_tokens=output, total_tokens=total)
        chat["usage"] = dict(prompt_tokens=1, completion_tokens=output, total_tokens=total)
    for adapter, data in [("openai_responses", resp), ("openai_chat", chat)]:
        check(adapter, case, data, complete, code, text, expected_usage)
```

2026-12-13 在源码 `d2612483272dc77a048835609dbd5ce30b760df4` 上复核。每个条件分别模拟两种协议的 HTTP 200。只验证响应分类，未执行工具或访问服务。

| 条件 | 远端状态与分类 | 业务输出与用量观察 |
| --- | --- | --- |
| json | `terminal / OK` | 完整对象，未报告用量 |
| named | `terminal / OK` | JSON 正文内有名为 `tool_calls` 的普通键，值为空数组。保留原文，未报告用量 |
| embedded | `terminal / OK` | 正文内含非空调用数组、调用 ID、函数名和参数。按普通数据返回，用量为 1、2、3 |
| embedded_mixed | `terminal / OUTPUT_INVALID` | 与 embedded 正文完全相同，另含协议层调用。拒绝业务输出，仍保留 1、2、3 的用量 |
| tool | `terminal / OUTPUT_INVALID` | 只有原生调用，无业务输出，未报告用量 |
| mixed | `terminal / OUTPUT_INVALID` | 合法正文与原生调用同时存在，Chat 仍标为 `stop`。拒绝业务输出，保留 1、2、3 的输入、输出与总量 |
| mixed_no_id | `unknown / OUTCOME_UNKNOWN` | 与 mixed 相比只缺响应 ID。保留用量，不据完成标记认定远端已终结 |
| mixed_bad_total | `terminal / OUTPUT_INVALID` | 与 mixed 相比只将总量改成 4。无业务输出，用量标为 `invalid` |
| valid | `terminal / OK` | 完整对象，用量为 1、2、3 |
| partial | `unknown / OUTCOME_UNKNOWN` | 响应与 valid 相同但捕获不完整，无业务输出，三项用量均未知 |
| bad_total | `terminal / OK` | 对象合格，1 + 2 与报告的 4 不符。用量标为 `invalid`，保留三项报告值 |
| no_id | `unknown / OUTCOME_UNKNOWN` | 捕获完整，缺响应 ID。无输出，仍保留 1、2、3 的用量报告 |
| over | `terminal / OK` | 对象合格，1、40、41 的用量自洽。分类函数未接收原请求限额 |

只用空数组无法验证这一边界。Chat 对消息层的空 `tool_calls` 也可接受。对照 `embedded` 和 `embedded_mixed`，保持正文、完成标记和用量不动，仅在 Responses 的 `output` 中增加 `function_call`，或在 Chat 的 `message` 上增加非空 `tool_calls`。不要靠扫描正文中的键名判断协议。即使能从正文解析出完整的工具参数，也没有获得执行许可。

[用量解析](../src/infra_model_runtime/protocol.py#L89-L122)与输出分类分开。检查用量标签时也检查每个值及其类型，防止互换输入输出或把未知补零。分类函数返回 `OK` 只说明该层输出合格，不能由此推断结算、可读性或实际采用。示例在 Python 优化模式下也会显式报告偏差。实际请求构造和输入上限另见[协议测试](../tests/test_r2_protocol.py)。

## 从分类结果到应用读取

上段代码只调用 `protocol.interpret`。R2 在[应用原请求限额](../src/infra_model_runtime/model.py#L85-L97)后才确定调用结果，另按[用量观察](../src/infra_model_runtime/runtime.py#L465-L475)更新预留。消费方应通过 `ModelRuntime.status`、`read_result` 和 `budget` 分别核对。

下表记录 R2 已完成本次本地结算后的观察。未终结的调用仍可能需要继续核对。用[串行测试夹具](../tests/test_r2_model.py#L16-L54)分别选择两种适配器，每个场景从空库开始，`output_limit=32`，用传输替身返回相应响应。已用与预留按输出 token 计，不能直接折算货币。两种适配器结果一致。

| 条件 | 结算后 R2 状态码 | 当前及历史读取 | 已用 / 仍预留 | 执行槽与隔离 |
| --- | --- | --- | --- | --- |
| valid | `OK` | 均可读 | 2 / 0 | 释放，未隔离 |
| json，未报告用量 | `OK` | 均可读 | 0 / 32 | 释放，未隔离 |
| mixed | `OUTPUT_INVALID` | 均不可读 | 2 / 0 | 释放，未隔离 |
| partial | `OUTCOME_UNKNOWN` | 均不可读 | 0 / 32 | 占用，未隔离 |
| no_id | `OUTCOME_UNKNOWN` | 均不可读 | 2 / 30 | 占用，未隔离 |
| bad_total | `USAGE_CONTRACT_VIOLATION` | 均不可读 | 2 / 30 | 释放，隔离新发放 |
| over | `USAGE_CONTRACT_VIOLATION` | 均不可读 | 40 / 0 | 释放，隔离新发放 |

这里的不可读均为 `read_result` 返回错误 `UNAVAILABLE`。已用为零且仍有预留时，不能断言实际消耗为零。重新打开同一临时库、重放原提交并再次运行原请求后，读回、预算和状态保持一致，传输替身只收到一次调用。上述结果限于所列 R2 条件，宿主接入还要核对自身权限与业务资格。

2026-12-13 首轮另将上表除 `mixed_no_id`、`mixed_bad_total` 外的十一种响应分别送入两种适配器的 R2 传输替身。对新增的一对样例，`embedded` 的当前和历史读取均原样返回 JSON 文本，`embedded_mixed` 均返回 `UNAVAILABLE`。两组都计入 2 个输出 token，释放预留和执行槽。重开临时库后，以同一输入重放原登记和运行，读回与预算保持，未再次发送。这里复核的是普通重开。

### 混合输出同时缺少身份或用量异常

在两种适配器上分别固定 `mixed` 的正文、原生调用及完成标记，每次只改一个字段。两项对照都没有可交付结果，但核对方向不同。

| 条件 | R2 状态码 | 已用 / 仍预留 | 执行槽与隔离 |
| --- | --- | --- | --- |
| mixed_no_id | `OUTCOME_UNKNOWN` | 2 / 30 | 占用，未隔离 |
| mixed_bad_total | `USAGE_CONTRACT_VIOLATION` | 2 / 30 | 释放，隔离新发放 |

缺少响应 ID 时，先保留已报告的输出用量，不能据协议内容确认终结。总量矛盾时，协议层已拒绝输出，R2 仍会[优先报告用量异常](../src/infra_model_runtime/model.py#L85-L97)。仅看预算数字或仅看业务结果不可读，都分不出这两个场景。核对原请求时同时查看 `status(namespace, request_id)` 返回的 `call.terminal`、`usage_status` 和 `budget()` 返回的 `execution_occupied`、`quarantined`。

本轮各取 13 种响应，分别经两种 R2 适配器核对。每个场景在重开前后各做当前、历史两次读取，共 104 次。再次登记并运行原请求后，预算与状态保持，每个场景只有一次模拟发送。下节三个中断点仍按最初七种场景统计。

### 进程中断后先核对原调用

[`status`](../src/infra_model_runtime/model.py#L391-L399) 可以从持久捕获中重新计算分类。在响应已保存、结算尚未提交的窗口，即使看到 `remote_state=terminal` 和 `code=OK`，`call.terminal` 也可能仍为 false。此时不能交付、释放执行槽或把分类结果当成已记账用量。

以表中 valid 为例，传输替身已返回完整响应。新进程沿原 namespace 和请求 ID 调用 [`recover`](../src/infra_model_runtime/model.py#L441-L462)，再核对 `call`、读回和预算。

| 中断位置 | 新进程恢复前 | 本地恢复后 |
| --- | --- | --- |
| 捕获事务提交前 | 无已保存回包，调用未知，预留 32 | 仍无终结证据，结果不可读，保留执行槽与预留 |
| 捕获事务提交后或结算事务提交前 | 已有回包，分类 OK，调用仍为 unknown，结果不可读，预留 32 | 调用结算为 ok，结果可读，已用 2，预留 0，释放执行槽 |

复核覆盖结算表中的七种响应、两种适配器和三个中断点。每组在隔离子进程中断，在新进程检查、恢复并重放已发放的原请求，传输替身总共只被调用一次。有保存回包时仍按各自分类处理，不能将 valid 的结论套到用量异常或不完整捕获。无回包时 `recover` 只核对本地记录，不向服务商查询或补发。另见[进程恢复回归](../tests/test_r2_process_recovery.py)。

## 如果消费者需要原生工具调用

下列为未来接入的候选检查项，尚未实现或验收。当前 JSON 合同保持不变。

1. 明确声明协议能力和版本。工具名、参数结构和数量均有界。能力不符时在发放前说明缺口。
2. 单独验证普通回答、工具选择、参数校验、按调用 ID 回传结果及最终回答。错误、重复或不匹配的 ID 不能触发重复执行。
3. 宿主负责允许使用哪些工具及其执行授权。Runtime 保留逐次模型调用的身份、用量和终结事实。多轮均计入原任务预算，并检查取消和期限。
4. 模型调用或工具执行的结果未知时，分别按原身份核对。用中断和重复回执验证恢复，不能因收到工具请求就把工具记为执行成功。
