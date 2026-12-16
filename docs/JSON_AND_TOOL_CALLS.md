# JSON 输出与原生工具调用

使用 [R2 串行调用](R2_CONTRACT.md) 或 [R3 宿主接入](R3_HOSTED_CONTRACT.md) 时，先确定应用需要哪种交付。

| 应用需要 | 当前能力 |
| --- | --- |
| 程序选定输入，模型返回结构化建议 | 支持有限的非流式 JSON 对象。宿主还要校验业务字段和权限 |
| 模型从一组工具中选择操作，宿主回传对应结果，模型继续回答 | 当前适配器没有这套协议。宿主接入和内容确认也不会增加工具能力 |

[请求构造](../src/infra_model_runtime/protocol.py#L98-L120)在 Responses 中固定 `tools=[]`，在 Chat Completions 中不声明工具。[响应解释](../src/infra_model_runtime/protocol.py#L163-L237)分别判断远端是否终结、输出是否符合协议和用量是否已知。含工具名称的普通 JSON 仍是数据，不能据此执行操作。

## 离线复核

从仓库根目录用项目解释器执行下段代码。它在内存构造响应，先核实所加载的模块来自当前源码，再检查捕获、终结、分类、输出和用量。`response_received` 表示已收到响应头，仍需单独核对捕获是否完整。示例使用内部函数，应用仍使用公共接口。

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
    if case in ("no_id", "mixed_no_id", "mixed_no_id_bad_total"):
        del envelope["id"]
    raw = json.dumps(envelope).encode()
    r = protocol.interpret(adapter, 200, raw, complete, sent="response_received")
    u = r["usage"]
    counts = (u["input_tokens"], u["output_tokens"], u["total_tokens"])
    got = (r["send_state"], r["capture_complete"], r["remote_state"], r["finish_reason"],
           r["code"], r["output_text"], u["status"], *counts)
    if code == "OUTCOME_UNKNOWN":
        state, reason = "unknown", None
    else:
        state = "terminal"
        reason = "completed" if adapter == "openai_responses" else (
            "tool_calls" if case == "tool" else "stop")
    want = ("response_received", complete, state, reason, code, text, *expected_usage)
    if (r["capture_complete"] is not complete or got != want
            or any(n is not None and type(n) is not int for n in counts)):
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
    ("mixed_no_id_bad_total", True, "OUTCOME_UNKNOWN", None, invalid),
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
    mixed = case == "embedded_mixed" or case == "mixed" or case.startswith("mixed_")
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
        total = 4 if case.endswith("bad_total") else 1 + output
        resp["usage"] = dict(input_tokens=1, output_tokens=output, total_tokens=total)
        chat["usage"] = dict(prompt_tokens=1, completion_tokens=output, total_tokens=total)
    for adapter, data in [("openai_responses", resp), ("openai_chat", chat)]:
        check(adapter, case, data, complete, code, text, expected_usage)
```

2026-12-13 在基线 `d2612483272dc77a048835609dbd5ce30b760df4` 和本次整数解析修复后分别复核。每个条件分别模拟两种协议的 HTTP 200。这段示例只验证响应分类，未执行工具或访问服务。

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
| mixed_no_id_bad_total | `unknown / OUTCOME_UNKNOWN` | 缺响应 ID 且总量为 4。无业务输出，用量仍为 `invalid` |
| valid | `terminal / OK` | 完整对象，用量为 1、2、3 |
| partial | `unknown / OUTCOME_UNKNOWN` | 响应与 valid 相同但捕获不完整，无业务输出，三项用量均未知 |
| bad_total | `terminal / OK` | 对象合格，1 + 2 与报告的 4 不符。用量标为 `invalid`，保留三项报告值 |
| no_id | `unknown / OUTCOME_UNKNOWN` | 捕获完整，缺响应 ID。无输出，仍保留 1、2、3 的用量报告 |
| over | `terminal / OK` | 对象合格，1、40、41 的用量自洽。分类函数未接收原请求限额 |

对照 `embedded` 和 `embedded_mixed`，保持正文、完成标记和用量不动，仅在 Responses 的 `output` 中增加 `function_call`，或在 Chat 的 `message` 上增加非空 `tool_calls`。不要靠扫描正文中的键名判断协议。即使能从正文解析出完整的工具参数，也没有获得执行许可。

### 完成标记和工具字段要分别核对

[协议回归](../tests/test_r2_protocol.py#L66-L116)固定合法正文、身份及用量，每次只变更一个条件。

- Chat 的 `finish_reason=stop` 时，消息层的 `tool_calls` 可以缺省、为 `null` 或为空数组。`{}`、`false` 和非空数组都会触发 `OUTPUT_INVALID`。旧字段 `message.function_call` 即使是空对象也会触发同样的拒绝。
- 即使 Chat 消息上没有调用字段，仅把 `finish_reason` 改成 `tool_calls` 或 `function_call` 就会得到 `terminal / OUTPUT_INVALID`。改成 `null` 则是 `unknown / OUTCOME_UNKNOWN`。
- Responses 在 `completed` 时，无论 `function_call` 排在消息前还是消息后，均拒绝业务输出。仅有合法消息时，外层 `incomplete` 表示已终结但输出不合格，`in_progress` 仍属未知。两者都可以完整捕获。

[用量解析](../src/infra_model_runtime/protocol.py#L127-L160)与输出分类分开。检查用量标签时也检查每个值及其类型，防止互换输入输出或把未知补零。分类函数返回 `OK` 只说明该层输出合格，不能由此推断结算、可读性或实际采用。示例在 Python 优化模式下也会显式报告偏差。实际请求构造和输入上限另见[协议测试](../tests/test_r2_protocol.py)。

### 跨进程重放时的整数边界

同一响应在结算和重开数据库时都会被解析。旧版直接使用 Python 进程的十进制整数转换上限。响应正文中一个 641 位整数就可能在写入进程中通过，在上限为 640 的读取进程中被拒绝。反过来，放宽上限也可能让先前拒绝的整数通过解析。两种变化都可能令[历史核对](../src/infra_model_runtime/model.py#L296-L308)误报 `INTEGRITY_FAILURE`，阻止重开原库。

[当前解析器](../src/infra_model_runtime/protocol.py#L16-L85)对两种协议默认都按单个整数最多 4300 位处理，负号不计入位数，不修改进程设置。位置不同，超限的后果也不同。

| 输入位置 | 条件 | 结果 |
| --- | --- | --- |
| 外层回包的额外字段 | 4301 位整数 | 整个回包无法解释，远端状态未知，用量缺失 |
| 已确认终结的回包内，JSON 正文的字段 | 4301 位整数 | `OUTPUT_INVALID`，保留外层用量和终结事实 |
| 外层 `usage.total_tokens` | 4300 位整数 | JSON 可解析，但数值超过用量字段范围，R2 报 `USAGE_CONTRACT_VIOLATION`，保留有效的输出用量下界 |

[跨进程回归](../tests/test_r2_json_replay.py)用不同上限重开同一临时库，检查原文、分类、预算、占槽、隔离及重放不补发。旧版按自定义上限结算的记录可以在重开时逐条指定原响应身份与原上限。已捕获但未结算的回包和新请求始终使用 4300 位规则。具体条件见 [R2 合同](R2_CONTRACT.md#响应整数与历史兼容)。

## 从分类结果到应用读取

上段代码只调用 `protocol.interpret`。R2 在[应用原请求限额](../src/infra_model_runtime/model.py#L120-L133)后才确定调用结果，另按[用量观察](../src/infra_model_runtime/runtime.py#L465-L475)更新预留。消费方应通过 `ModelRuntime.status`、`read_result` 和 `budget` 分别核对。

下表记录 R2 已完成本次本地结算后的观察。未终结的调用仍可能需要继续核对。用[串行测试夹具](../tests/test_r2_model.py#L16-L54)分别选择两种适配器，每个场景从空库开始，`output_limit=32`，用传输替身返回相应响应。已用与预留按输出 token 计，不能直接折算货币。两种适配器结果一致。

| 条件 | 结算后 R2 状态码 | 当前及历史读取 | 已用 / 仍预留 | 执行槽与隔离 |
| --- | --- | --- | --- | --- |
| valid、embedded | `OK` | 均可读 | 2 / 0 | 释放，未隔离 |
| json、named | `OK` | 均可读 | 0 / 32 | 释放，未隔离 |
| tool | `OUTPUT_INVALID` | 均不可读 | 0 / 32 | 释放，未隔离 |
| mixed、embedded_mixed | `OUTPUT_INVALID` | 均不可读 | 2 / 0 | 释放，未隔离 |
| partial | `OUTCOME_UNKNOWN` | 均不可读 | 0 / 32 | 占用，未隔离 |
| no_id | `OUTCOME_UNKNOWN` | 均不可读 | 2 / 30 | 占用，未隔离 |
| bad_total | `USAGE_CONTRACT_VIOLATION` | 均不可读 | 2 / 30 | 释放，隔离新发放 |
| over | `USAGE_CONTRACT_VIOLATION` | 均不可读 | 40 / 0 | 释放，隔离新发放 |

这里的不可读均为 `read_result` 返回错误 `UNAVAILABLE`。可读时返回原始 JSON 文本。已用为零且仍有预留时，不能断言实际消耗为零。宿主接入还要核对[内容确认与交付资格](#r3-内容确认与业务读取)。

### 混合输出同时缺少身份或用量异常

固定 `mixed` 的正文、原生调用和完成标记，交叉改变响应 ID 是否存在、报告总量是否自洽。以下四种情况的当前和历史结果都不可读。

| 条件 | R2 状态码 | `call.terminal` | 已用 / 仍预留 | 执行槽与隔离 |
| --- | --- | --- | --- | --- |
| mixed | `OUTPUT_INVALID` | true | 2 / 0 | 释放，未隔离 |
| mixed_no_id | `OUTCOME_UNKNOWN` | false | 2 / 30 | 占用，未隔离 |
| mixed_bad_total | `USAGE_CONTRACT_VIOLATION` | true | 2 / 30 | 释放，隔离新发放 |
| mixed_no_id_bad_total | `USAGE_CONTRACT_VIOLATION` | false | 2 / 30 | 占用，隔离新发放 |

**用量异常不能证明远端已终结。** 最后两行的状态码、已用、预留和隔离都相同，执行槽却不同。缺少响应 ID 时，即使回包带有完成标记，仍需按原请求核对。R2 [优先报告用量异常](../src/infra_model_runtime/model.py#L120-L133)，同时保留已报告的输出用量下界。检查 `status(namespace, request_id)` 返回的 `call.terminal`、`remote_state`、`usage_status` 和 `budget()` 返回的 `execution_occupied`、`quarantined`。

在[双异常回归](../tests/test_r2_model.py#L132-L174)中，重开后重放原请求不会再次发送。另一个请求可以登记，但在[发放检查](../src/infra_model_runtime/runtime.py#L399-L415)中先遇到 `QUARANTINED`。不能据此推断槽位空闲。

两种适配器各 14 个场景，重开前后分别核对当前和历史读取，共 112 次。每个场景重放原登记和运行后，状态、回执与预算保持一致，传输替身只收到一次调用。

### 进程中断后先核对原调用

[`status`](../src/infra_model_runtime/model.py#L478-L494) 可以从持久捕获中重新计算分类。在响应已保存、结算尚未提交的窗口，即使看到 `remote_state=terminal` 和 `code=OK`，`call.terminal` 也可能仍为 false。此时不能交付、释放执行槽或把分类结果当成已记账用量。

以表中 valid 为例，传输替身已返回完整响应。新进程沿原 namespace 和请求 ID 调用 [`recover`](../src/infra_model_runtime/model.py#L567-L575)，再核对 `call`、读回和预算。

| 中断位置 | 新进程恢复前 | 本地恢复后 |
| --- | --- | --- |
| 捕获事务提交前 | 无已保存回包，调用未知，预留 32 | 仍无终结证据，结果不可读，保留执行槽与预留 |
| 捕获事务提交后或结算事务提交前 | 已有回包，分类 OK，调用仍为 unknown，结果不可读，预留 32 | 调用结算为 ok，结果可读，已用 2，预留 0，释放执行槽 |

另以 14 种响应、两种适配器和三个中断点复核 84 组。每组在隔离子进程中用 `SIGKILL` 中断，在新进程检查、恢复并重放已发放的原请求，传输替身只收到一次调用。恢复前后均核对当前与历史读取、预算、应用结算次数和 SQLite 完整性。有保存回包时仍按各自分类处理，不能将 valid 的结论套到用量异常或不完整捕获。无回包时 `recover` 只核对本地记录，不向服务商查询或补发。另见[进程恢复回归](../tests/test_r2_process_recovery.py)。

### 发放记录来自不同时点

[串行历史测试](../tests/test_r2_history_integrity.py#L208-L304)先模拟请求已经发送、回包尚未持久化时中断。正常重开仍保留一次发放和 32 个输出 token 的预留，重放不再发送。

再在临时库中保留最新发放时间，单独将调用和任务两行换回发放前的快照。两行各自的摘要都正确，合起来却无法解释本库最后一次发放。修复前，重开可能把原请求当成待发请求。现在重开、原实例重放和恢复均报 `INTEGRITY_FAILURE`，不读外部副本、不补发、不改库。

测试还覆盖同一毫秒内连续发放、仍占槽或已隔离的请求之后出现更晚发放、两条记录同时阻止发放。详见[串行发放历史](R2_CONTRACT.md#串行发放历史)。

### 同一修订内更换批准

同一目标先用批准 A 发放请求，随后换成批准 B，再发放第二个请求。两个请求的配置修订、模型和请求正文可以完全相同。若发放时间相差 1 毫秒，较早的请求却记为 B，较晚的请求记为 A，便与批准顺序矛盾。旧版 R3 在这种情况下可能把已经失效的结果当作当前结果交付。现在 R2 和 R3 均拒绝这组记录，保留原库供核对。

[换批回归](../tests/test_r2_history_integrity.py#L306-L346)还对照了时间相同的情形。两次都正常终结时，仅凭时间无法确认谁先发放。如果按 A、B 的顺序能解释记录，就允许打开。若使用 A 的请求仍占槽或已触发用量隔离，随后便无法再用 B 发放，此时即使两个时间相同也会拒绝。

[切换目标回归](../tests/test_r2_history_integrity.py#L348-L383)覆盖原目标配置变化后又恢复的情况。等待中的请求仍可按原批准发放。若该批准在原配置恢复前已撤销，且先前的发放顺序排除了更早的机会，就报 `INTEGRITY_FAILURE`。判断只使用已保存的控制顺序、配置和发放记录，不补造精确时序。

## R3 内容确认与业务读取

[宿主回环测试](../tests/test_r3_tool_delivery.py)用两种适配器各发出六个合成请求。正文始终是含工具参数的同一段 JSON。内容端口成功写入响应后故意丢失确认回执，随后重开原协调库，按原请求调用 [`recover`](../src/infra_model_runtime/hosted.py#L360-L371)。

**确认前**，[`status`](../src/infra_model_runtime/model.py#L478-L494) 已能从暂存回包报告分类，甚至可以显示 `OK`。此时 `call.observation_revision=0`，执行槽仍占用，已用 0、预留 32。读取原响应报 `CONTENT_PENDING`，当前和历史业务读取均报 `UNAVAILABLE`。

**重开协调库后**，[测试暂时撤销应用读权，再显式恢复原请求](../tests/test_r3_tool_delivery.py#L103-L138)。`recover` 在返回状态时报告 `DENIED`，原响应也不能读取。此时另开数据库连接核对，应用结算记录已提交。恢复读权后再次核对并重放，预算保持不变，每个原请求只触发一次应用结算。只有下表第一行的结算回调收到正文，其余五行的 `observation.output_text` 均为 `None`。收到 `DENIED` 时应按原请求核对，不能据此认定结算已回滚。

**读权恢复后**，六种情况都能用 `read_payload(namespace, request_id, "response")` 取回实际捕获的字节。只有第一行能通过 [`read_result`](../src/infra_model_runtime/hosted.py#L373-L381) 交付正文。其余五行即使请求历史结果也返回 `UNAVAILABLE`。

| 响应条件 | 恢复后的状态码 | `usage_status` | `call.usage_final` | 已用 / 仍预留 |
| --- | --- | --- | --- | --- |
| 正文内含调用数据，HTTP 200 | `OK` | known | true | 2 / 0 |
| 另有协议层调用，HTTP 200 | `OUTPUT_INVALID` | known | true | 2 / 0 |
| 与第二行同一响应体，实际比声明长度少 1 字节 | `OUTCOME_UNKNOWN` | missing | false | 0 / 32 |
| 与第二行同一响应体，完整收到 HTTP 429 | `RATE_LIMITED` | missing | false | 0 / 32 |
| 在第二行基础上去掉响应 ID | `OUTCOME_UNKNOWN` | known | false | 2 / 30 |
| 在第五行基础上把总量加 1 | `USAGE_CONTRACT_VIOLATION` | invalid | false | 2 / 30 |

前两行释放执行槽，后四行保持占用，最后一行还隔离新发放。`usage_status=known` 只表示这次报告的数值自洽，缺响应 ID 时仍不能确认最终用量。核对原始响应时，即使字节能解析成完整对象，也不能绕过 HTTP 状态、捕获完整性和业务读权，将其当成交付结果或工具授权。

### 读取期间撤销批准

即使第一行已经成功结算，交付时仍要核对[原目标和批准身份](../src/infra_model_runtime/hosted.py#L164-L174)。[双句柄测试](../tests/test_r3_tool_delivery.py#L156-L174)让第一次资格检查通过，再由另一句柄在读取响应内容期间撤销批准。这次 `read_result` 返回 `STALE`，再次读取也是如此。即使用新编号重新批准同一目标，原结果仍不能作为当前结果交付。测试中应用保留了历史读权，`history=True` 仍可读回原文。历史读取不能代替当前采用检查，也不授予执行工具的权限。

区分默认目标切换与撤销批准。仅切换默认目标时，原目标配置和批准仍有效，测试宿主允许当前读取。取消原调用后，已成功结算的结果在当前读取时返回 `CANCELLED`，已发生的用量保留。以上读取结论限于所述 R3 条件，应用还可按自己的规则拒绝交付。

### 复制与结算分别核对

[复制和恢复测试](../tests/test_r3_tool_delivery.py#L177-L266)模拟响应第一次保存失败。用户主动复制时，如果应用在查询内容期间撤回读权，本次复制不再发起写入，原调用仍预留 32 个输出 token。随后按原请求恢复，运行库可以保存原响应并结算，返回状态时仍报 `DENIED`。恢复读权后可核对原文，模型只调用一次，应用只结算一次。详见 [R3 的内容确认顺序](R3_HOSTED_CONTRACT.md#正常链及失败接续)。

原响应的历史整数上限只影响解析。[历史兼容测试](../tests/test_r2_json_replay.py#L196-L228)还核对了批准与请求的登记修订。即使响应字节和结算都能重现，若记录指向后续配置修订才产生的批准，也会拒绝打开。可核对的范围见 [R2 合同](R2_CONTRACT.md#响应整数与历史兼容)。

### 取消时还需做哪些工作

[原请求取消测试](../tests/test_r3_tool_delivery.py#L268-L339)分别在输入和请求正文的首次查询、写入完成、读回三个时点取消。发放前，`run` 一旦观察到取消，就停止自动准备。已开始的写入可以完成读回和确认，后续不会再为这次发放复制下一项。此时发放次数和预留均为零。仍有历史读权时，用户可以显式复制原内容。

发放后，在查询待保存的响应时取消，仍须完成原响应保存与结算。测试中模型只调用一次，消耗 2 个输出 token，执行槽和剩余预留均释放。当前读取报 `CANCELLED`，获准的历史读取可以核对原文。只有已确认终结且用量完整的回包才有这里的释放结果。

### 另一实例已捕获响应但尚未结算

[两实例接续测试](../tests/test_r3_tool_delivery.py#L373-L425)让第一个实例准备输入或请求正文。第二个实例先发放并捕获完整响应，保存外部副本时中断，随后应用撤回了读权。第一个实例恢复执行时，发现原请求已发放，就按原身份接续响应确认和结算。返回状态仍报 `DENIED`，原始响应和历史结果仍受应用读权约束。

用例分别在两项内容的首次查询和读回时交错。每次均在再次调用 `run` 或 `recover` **之前**核对预算与应用结算记录，避免重试掩盖首次遗漏。样例回包终结且用量完整，此时已用 2、预留 0、占槽 0，应用仅结算一次。没有捕获时仍保留未知占用。

### 回包在恢复检查之后才到达

如果 R3 在检查原请求时尚未捕获响应，`recover` 按该次只读快照返回。另一个实例可能随后捕获甚至已结算响应。此前的返回值只描述检查当时的状态。按原身份再次恢复时，先向绑定的内容端口核对实际响应，再接续结算。

[延迟到达回归](../tests/test_r3_tool_delivery.py#L428-L493)覆盖外部副本待保存、已确认未结算、已确认但缺失、字节不一致和另一实例已结算。已确认的副本缺失或不符时，恢复报 `INTEGRITY_FAILURE`，不从本地暂存补写。核实原副本恢复后再接续，所有场景均只调用一次模型、结算一次。

## 如果消费者需要原生工具调用

下列为未来接入的候选检查项，尚未实现或验收。当前 JSON 合同保持不变。

1. 明确声明协议能力和版本。工具名、参数结构和数量均有界。能力不符时在发放前说明缺口。
2. 单独验证普通回答、工具选择、参数校验、按调用 ID 回传结果及最终回答。错误、重复或不匹配的 ID 不能触发重复执行。
3. 宿主负责允许使用哪些工具及其执行授权。Runtime 保留逐次模型调用的身份、用量和终结事实。多轮均计入原任务预算，并检查取消和期限。
4. 模型调用或工具执行的结果未知时，分别按原身份核对。用中断和重复回执验证恢复，不能因收到工具请求就把工具记为执行成功。
