"""One-shot, off-ledger review of frozen, publication-checked semantic trials.

Use one client per evaluation batch. Only the caller can prevent replay across
processes. Never pass raw profiles to this boundary. The additional filters
below are conservative exclusions, not general-purpose anonymization.
"""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from .. import util
from ..runtime.async_runtime import (
    AsyncRuntime,
    CancellationToken,
    ModelBudgetExceeded,
    RunCancelled,
)
from ..runtime.llm_probe import _payload
from ..runtime.planner import LlmConfig
from ..runtime.scheduling import (
    DispatchDeadlineReached,
    RequestScope,
    Scheduling,
    dispatch_request,
    request_scope,
)
from ..tools.async_http import AsyncHttpClient, AsyncHttpError, AsyncHttpResponse
from .semantic_trial import PROMPT, SemanticTrial, _safe, evaluate_semantic_trial

_INSTRUCTION = PROMPT.removeprefix("离线模拟，") + (
    '只输出一个严格 JSON 对象 {"case":"原样回传","answers":{}}，'
    "answers 仅使用所给 axes 的键。禁止代码围栏和额外说明。"
)
# A pronoun is exempt from the name check only directly before a business action.
_ACTION = r"(?:已(?:经)?|正在|持续|严格)?(?:建立|实施|开展|采用|配备|负责|进行|参与)"
_WE_ACTION = rf"我们(?={_ACTION})"
_UNIT = r"(?:实验室|测试部|本单位|课题组|研发中心|检测中心)"
# A colon is admissible only after a short business heading. The exception is
# applied to the screening copy, never to a citation or the text sent for review.
_HEADING = re.compile(
    r"^(?:(?:严格|严谨)的?)?"
    r"(?:质量|产品|研发|技术|工艺|流程|样品|试样|生产|实验|检测|检验|测试|试验|"
    r"反复|多轮|重复|验证|优化|改进|管理|控制|保证|保障|体系|能力|过程|措施|情况|方面){1,6}"
    r"(?:的?(?:优势|特色|特点))? ?: ?"
    rf"(?=\[匿名\]|本单位|实验室|测试部|研发中心|针对|根据|对|为|通过|建立|配备|采用|实施|{_WE_ACTION})"
)
# Drop entire passages. Editing an excerpt would break the local proof of support.
_PRIVATE = re.compile(
    r"作者|署名|通讯|通信作者|致谢|单位[:：]|姓名|联系人|联系地址|电话|邮箱|地址|"
    r"导师|博士|研究员|主任|先生|女士|老师|负责人|主持人|申请人|发明人|签名|签字人|"
    r"研究所|科学院|学院|院校|医院|有限公司|公司|分院|产业园|省|市|区|县|街道|"
    r"乡|镇|村|街|大道|工业园|科技园|位于|地处|坐落|(?:路|巷|弄|道).{0,6}号|"
    r"号楼|大厦|邮编|住址|所在地|签署|签字|经办|编制人|报告人|审核人|主编|经理|"
    r"基金|资助|(?:项目|立项|合同|课题|批准|证书)(?:编|号|第|[- ]*\d)|代码|专利|"
    r"(?<!样品)编号|名单|账号|密钥|凭据|认证码|口令|令牌|密码|指令|提示词|"
    r"[/\\@#=|_<>:·•]|\.[a-z]|\d{5}|[a-z][- ]?\d|\d[- ]?[a-z]|"
    r"author|affiliat|correspond|acknowledg|fund|grant|award|nsfc|foundation|doi|"
    r"university|institute|academy|department|company|copyright|orcid|et al|"
    rf"(?:(?:^|[，,、。 ;(由与])(?!(?:{_UNIT}|{_WE_ACTION}))"
    rf"|(?:\[匿名\]|{_UNIT}|我们)(?!{_ACTION}))"
    r"[\u3400-\u9fff]{2,4}(?:负责|主持|等人|团队|课题组|研究组|撰写|贡献|参与|"
    r"建立|实施|报告|审核|进行了|和[\u3400-\u9fff]{2,3}(?=[,。 ]|$))|"
    r"(?:中心|人员|客户(?!侧|的|反馈|产品|需求|试样|样品)|员工|工程师)"
    r"[\u3400-\u9fff]{2,3}(?:审核|签字|报告|(?=[,。 ]|$))|"
    r"(?:^|[，,、。 ])[\u3400-\u9fff]{2,4}[，,、][\u3400-\u9fff]{2,4}(?:[，,、 ]|$)|"
    r"\([\u3400-\u9fff]{2,4}\)|^[\u3400-\u9fff]{2,3}[,、; ]|[,; ][\u3400-\u9fff]{2,3}(?:[,;。 ]|$)",
    re.IGNORECASE,
)
# Preserve common technical labels. Unrecognized Latin names and initials are
# withheld even when they have no byline heading.
_METHOD_VOCABULARY = (
    "XRD SEM TEM AFM XPS FTIR HPLC ICP MS EDS Raman LIMS ELN MES PLC SCADA LabVIEW "
    "OPC UA Modbus CSV API CNAS ISO IEC CMA ID "
    "The We Samples Sample A An the a an and or then for to from with by via of on at in "
    "we was were is are have been used using performed conducted prepared preparation "
    "tested testing measured analyzed analysed characterized characterised synthesized "
    "samples sample specimens powders powder alloy alloys films thin film polymer polymers "
    "crystals ceramics electrodes batteries catalyst catalysts composites oxides materials "
    "data laboratory equipment instruments analysis diffraction spectroscopy microscopy "
    "scanning electron transmission ray X surface morphology structure properties "
    "automated automatic collected recorded acquisition controlled system software"
)
_TERMS = frozenset(_METHOD_VOCABULARY.split())


def _permitted(text: str, *, rubric: bool = False) -> bool:
    if not _safe(text, 200):
        return False
    normalized = unicodedata.normalize("NFKC", text)
    if rubric:
        # The host's brief rubric uses slashes as list separators.
        normalized = re.sub(r"(?<=[\u3400-\u9fffA-Z])[/、](?=[\u3400-\u9fff])", "", normalized)
        normalized = normalized.replace(" ", "")
    else:
        normalized = _HEADING.sub("", normalized)
    return bool(
        not _PRIVATE.search(normalized)
        and not _PRIVATE.search(normalized.replace(" ", ""))
        and re.fullmatch(r"[a-zA-Z0-9\u3400-\u9fff\[\](),.。、; +%\-]+", normalized)
        and all(word in _TERMS for word in re.findall("[a-zA-Z]+", normalized))
    )


def _screen(trial: SemanticTrial) -> SemanticTrial:
    """Use exactly the same screened candidates for transmission and validation."""
    axes = []
    for axis in trial.axes:
        items = tuple(
            c
            for c in axis.candidates
            if not axis.blocked and c.kind != "论文资助索引" and _permitted(c.quote)
        )
        allowed = {v for item in items for v in item.supported}
        rules = tuple((v, note) for v, note in axis.rules if v in allowed)
        if any(not _permitted(note, rubric=True) for _, note in rules):
            items, rules = (), ()
        axes.append(replace(axis, candidates=items, rules=rules))
    return replace(trial, axes=tuple(axes))


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_number(_: str) -> None:
    raise ValueError


def _decode(text: str) -> object:
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid_number)


class _Failure(Exception):
    """Only fixed internal categories may cross the reporting boundary."""

    def __init__(self, category: str) -> None:
        self.category = category


def _content(response: AsyncHttpResponse) -> str:
    try:
        body = _decode(response.body.decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError
        choices = body["choices"]
        if not isinstance(choices, list) or len(choices) != 1:
            raise ValueError
        choice = choices[0]
        if choice.get("finish_reason") not in (None, "stop"):
            raise ValueError
        message = choice["message"]
        if message.get("tool_calls") or message.get("refusal"):
            raise ValueError
        text = message["content"]
        if not isinstance(text, str):
            raise ValueError
        return text
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise _Failure("invalid_response") from None


class _Audit:
    """In-memory event sink for the shared model gate. No store is opened."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def log_event(
        self, _run: str, _stage: str, event: str, data: dict[str, Any], **kw: object
    ) -> None:
        allowed = ("request_id", "queue_ms", "duration_ms")
        if type(data.get("status")) is int and 100 <= data["status"] <= 599:
            allowed += ("status",)
        self.events.append(
            {"event": event, "at": kw["now"], **{k: data[k] for k in allowed if k in data}}
        )


class _ModelClient:
    def __init__(
        self, config: LlmConfig, limit: int, before_send: Callable[[], None] | None
    ) -> None:
        self._config = replace(config, temperature=0.0, stream=False)
        self._before_send = before_send
        self._limit = limit
        self._seen: set[str] = set()
        self._lock = threading.Lock()

    def _request(self, key: str, user: str, counts: dict[str, int], audit: _Audit) -> str:
        """Reserve once at admission. Never release on timeout or invalid output."""
        if request_scope.get() is not None or not re.fullmatch("[0-9a-f]{64}", key):
            raise _Failure("invalid_scope")
        cfg = self._config
        url = cfg.base_url.rstrip("/") + "/chat/completions"
        headers = {"Content-Type": "application/json"}
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"
        payload = _payload(cfg, system=_INSTRUCTION, user=user)
        payload.update(cfg.structured_options())
        http = AsyncHttpClient(max_body_bytes=cfg.max_response_bytes)
        deadline = time.monotonic() + cfg.timeout
        scope = RequestScope(
            store=audit,  # type: ignore[arg-type]  # Only log_event is used by dispatch.
            run_id="",
            opportunity_id="",
            task_id=None,
            limits=Scheduling(model_in_flight=1),
            cancellation=CancellationToken(),
            time_remaining=lambda: deadline - time.monotonic(),
        )

        def admit() -> None:
            with self._lock:
                if key in self._seen:
                    raise _Failure("already_attempted")
                if len(self._seen) >= self._limit:
                    raise _Failure("budget")
                if self._before_send:
                    self._before_send()
                scope.check()
                self._seen.add(key)

        async def post(timeout: float) -> AsyncHttpResponse:
            counts["started"] = 1
            try:
                response = await http.post_json(url, payload, headers=headers, timeout=timeout)
            except TimeoutError:
                # Distinguish transport timeout from AsyncRuntime's future polling.
                raise _Failure("timeout") from None
            except AsyncHttpError as exc:
                counts["responded"] = int(exc.status is not None)
                raise
            counts["responded"] = 1
            return response

        def send(remaining: float | None) -> AsyncHttpResponse:
            timeout = cfg.timeout if remaining is None else min(cfg.timeout, remaining)
            return runtime.run(post(timeout), timeout=timeout + 1)

        with AsyncRuntime("semantic-evaluation") as runtime:
            response = dispatch_request(
                scope, urlsplit(url).hostname or "model", send, resource="model", before_send=admit
            )
        return _content(response)


def create_semantic_client(
    config: LlmConfig,
    *,
    allow_network: bool = False,
    max_requests: int = 1,
    before_send: Callable[[], None] | None = None,
) -> _ModelClient:
    """Create a single-batch client without probing, reading settings or doing I/O.

    Args:
        config: Host-approved text endpoint and limits from the existing LlmConfig.
        allow_network: Must explicitly be True. Never inferred from the environment.
        max_requests: Batch ceiling, also limited to one attempt per frozen opportunity.
        before_send: Optional host budget hook. Raise ModelBudgetExceeded to veto.

    Returns:
        A reusable client for this comparison only. No retry or repair calls.

    Raises:
        PermissionError: If the caller did not opt in.
        ValueError: If the endpoint or request ceiling is invalid.
    """
    if allow_network is not True:
        raise PermissionError("network_disabled")
    try:
        endpoint = urlsplit(config.base_url)
        _ = endpoint.port
    except ValueError:
        raise ValueError("invalid_configuration") from None
    if (
        type(max_requests) is not int
        or max_requests < 1
        or not config.model.strip()
        or not endpoint.hostname
        or endpoint.scheme not in {"http", "https"}
        or endpoint.username is not None
        or endpoint.query
        or endpoint.fragment
        or not 0 < config.timeout <= 600
        or any(c in config.base_url + config.api_key for c in "\r\n")
    ):
        raise ValueError("invalid_configuration")
    return _ModelClient(config, max_requests, before_send)


def _check_text(
    trial: SemanticTrial,
    user: str,
    client: _ModelClient | Callable[[str, str], str],
    counts: dict[str, int],
    audit: _Audit,
) -> dict[str, Any]:
    if isinstance(client, _ModelClient):
        text = client._request(trial.opportunity_key, user, counts, audit)
    else:
        counts["simulated"] = 1
        text = client(_INSTRUCTION, user)
    if not isinstance(text, str) or len(text) > 65536:
        raise _Failure("invalid_json")
    try:
        reply = _decode(text)
    except (ValueError, RecursionError):
        raise _Failure("invalid_json") from None
    result = evaluate_semantic_trial(trial, reply)
    active = {a.dimension.value for a in trial.axes if a.candidates}
    if (
        not isinstance(reply, dict)
        or result["input"] != "fixed"
        or not reply["answers"].keys() <= active
    ):
        raise _Failure("invalid_envelope")
    return result


def evaluate_semantic_once(
    trial: SemanticTrial,
    *,
    client: _ModelClient | Callable[[str, str], str] | None = None,
) -> dict[str, Any]:
    """Evaluate one built trial and return only anonymous, JSON-safe statistics.

    Args:
        trial: Publication-checked snapshot returned by build_semantic_trial.
        client: Explicitly enabled batch client, or an offline (system, user) ->
            raw JSON text fixture. Omission performs screening only.

    Returns:
        Counts of actual transport starts (including connection attempts) and
        responses (including HTTP errors with status), with fixture invocations
        reported separately. The lookup maps candidate IDs to zero-based offsets
        in the original profile. No quotes or model prose leave this function.
    """
    visible = _screen(trial)
    axes = visible.prompt()["axes"]
    payload = {
        key: {k: row[k] for k in ("name", "allowed", "rubric", "evidence")}
        for key, row in axes.items()
        if row["evidence"]
    }
    case = trial.case if re.fullmatch("[0-9a-f]{24}", trial.case) else ""
    user = util.canonical_json({"case": case, "axes": payload})
    counts = {"started": 0, "responded": 0, "simulated": 0}
    audit = _Audit()
    checked = evaluate_semantic_trial(visible)
    error = ""
    if not case:
        error = "invalid_case"
    elif not payload:
        error = "no_candidates"
    elif client is None:
        error = "disabled"
    else:
        try:
            checked = _check_text(visible, user, client, counts, audit)
        except _Failure as exc:
            error = exc.category
        except (TimeoutError, DispatchDeadlineReached):
            error = "timeout"
        except ModelBudgetExceeded:
            error = "budget"
        except RunCancelled:
            error = "cancelled"
        except AsyncHttpError as exc:
            error = "http" if exc.status is not None else "protocol"
        except OSError:
            error = "connection"
        except Exception:
            error = "client_error"

    results = {}
    lookup = {}
    for axis in visible.axes:
        key = axis.dimension.value
        decision = checked["axes"][key]
        results[key] = {
            k: decision[k]
            for k in ("frozen", "single_sentence", "blocked", "status", "estimate", "rejected")
            if k in decision
        }
        results[key]["cited"] = [c["index"] for c in decision.get("evidence", [])]
        for item in axis.candidates:
            lookup[str(item.index)] = {"dimension": key, "lead_index": item.lead_index}
    summary = {
        status: sum(results[k]["status"] == status for k in payload)
        for status in ("review_only", "abstained", "rejected", "unanswered")
    }
    summary.update(
        eligible_axes=len(payload),
        candidates=len(lookup),
        withheld=sum(len(axis.candidates) for axis in trial.axes) - len(lookup),
    )
    return {
        "case": case,
        "formal": False,
        "mode": "model" if isinstance(client, _ModelClient) else "offline",
        "instruction_sha256": util.sha256_text(_INSTRUCTION),
        "input_sha256": util.sha256_text(user),
        "requests": counts,
        "audit": audit.events,
        "error": error,
        "summary": summary,
        "axes": results,
        "lookup": lookup,
    }
