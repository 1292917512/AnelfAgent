"""System One HTTP 客户端，供云端与自部署判断服务共用。

契约（docs.typesafe.ai/api）：POST {base_url}/v1/systemone，可选 Bearer 认证；
文本请求使用 JSON；视觉请求使用服务商原生编码，响应 answers 按问题键返回。
单题无效记入 missing；整批不可用时抛出 JudgmentError，由引擎选择回退通道。

模型看到：调用方提供的状态、题目与可选图片；无效答案不参与决策。
Token：不增加问题或内容；部分答案有效时不重试整批，避免重复推理。
缓存：仅校验返回结果，不修改任何模型上下文前缀。
"""
from __future__ import annotations

from typing import Any, Dict

import httpx
from pydantic import ValidationError

from agent.judgment.images import MIB
from agent.judgment.protocol import FilePart, JudgmentRequest
from agent.judgment.types import (
    Answer,
    BoxAnswer,
    BoxQuestion,
    ChoiceAnswer,
    ChoiceQuestion,
    IncompatibleRequest,
    JudgmentError,
    JudgmentProtocol,
    JudgmentUsage,
    NoulAnswer,
    NoulQuestion,
    Question,
    ScoreAnswer,
    ScoreQuestion,
)
from agent.llm.retry import retry_after_headers
from core.config import get_config_float
from core.log import log
from core.network import ProxyMode, async_network_client
from core.sanitizer import sanitize_text
from core.tool_errors import ErrorCause

_ENDPOINT = "/v1/systemone"


class SystemOneClient:
    """System One 协议客户端，统一地址解析、认证和答案校验。"""

    def __init__(self, *, base_url: str, api_key: str, timeout: float, use_proxy: bool = False,
                 protocol: JudgmentProtocol = "typesafe") -> None:
        self._protocol = protocol
        self._endpoint = self.resolve_endpoint(base_url, protocol)
        self._api_key = api_key.strip()
        self._timeout = timeout
        self._proxy_mode: ProxyMode = "proxy" if use_proxy else "direct"

    @staticmethod
    def resolve_endpoint(base_url: str, protocol: JudgmentProtocol = "typesafe") -> str:
        """接受服务根地址、版本前缀或完整端点，保留反向代理路径。"""
        try:
            url = httpx.URL(base_url.strip())
        except httpx.InvalidURL as exc:
            raise JudgmentError("判断服务地址无效", cause=ErrorCause.CONFIG, retryable=False) from exc
        if (url.scheme not in {"http", "https"} or not url.host
                or url.userinfo or url.query or url.fragment):
            raise JudgmentError(
                "判断服务地址须为 HTTP(S) 地址，不含用户名、密码、查询参数或片段",
                cause=ErrorCause.CONFIG, retryable=False,
            )
        path = url.path.rstrip("/")
        if protocol == "aliyun" and not path:
            path = "/compatible-mode"
        if path.endswith(_ENDPOINT):
            return str(url.copy_with(path=path))
        suffix = "/systemone" if path.endswith("/v1") else _ENDPOINT
        return str(url.copy_with(path=path + suffix))

    async def evaluate(
        self,
        request: JudgmentRequest, *, model: str,
    ) -> tuple[Dict[str, Answer], list[str], str, JudgmentUsage]:
        """批量评判问题，返回（有效答案, 缺失或无效题目, 实际模型版本, 用量）。"""
        payload, files = await request.encode(model, self._protocol)
        data = await self._post(payload, files)
        return self._parse_response(data, request.questions)

    async def _post(self, payload: Dict[str, Any], files: list[FilePart]) -> Dict[str, Any]:
        try:
            async with async_network_client(
                proxy_mode=self._proxy_mode,
                timeout=httpx.Timeout(self._timeout, connect=min(self._timeout, get_config_float("judgment_connect_timeout", 2.0))),
                headers={"Authorization": f"Bearer {self._api_key}"} if self._api_key else {},
            ) as client:
                if files:
                    request = client.build_request("POST", self._endpoint, files=files,
                                                   headers={"TypeSafe-Danger-Zone-Images": "true"})
                    if int(request.headers["content-length"]) > 32 * MIB:
                        raise IncompatibleRequest("Jev multipart 请求超过 32 MiB")
                    resp = await client.send(request)
                else:
                    resp = await client.post(self._endpoint, json=payload)
        except httpx.TimeoutException as exc:
            raise JudgmentError(
                "System One 请求超时", cause=ErrorCause.TIMEOUT, retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise JudgmentError(
                f"System One 网络错误: {exc}", cause=ErrorCause.NETWORK, retryable=True
            ) from exc
        except ValueError as exc:
            raise JudgmentError(f"判断服务网络配置无效: {exc}", cause=ErrorCause.CONFIG, retryable=False) from exc

        if resp.status_code == 200:
            try:
                data = resp.json()
            except ValueError as exc:
                raise JudgmentError(
                    "System One 响应不是合法 JSON", cause=ErrorCause.INTERNAL, retryable=True
                ) from exc
            if not isinstance(data, dict):
                raise JudgmentError(
                    "System One 响应结构无效", cause=ErrorCause.INTERNAL, retryable=True
                )
            return data
        error = self._http_error(resp)
        if error.cause == ErrorCause.PARAM and (files or "image" in payload or "images" in payload):
            raise IncompatibleRequest(str(error))
        raise error

    async def check_connectivity(self) -> None:
        """仅发送无凭据、无正文的 HEAD 检查服务可达性，不调用推理端点的 POST。"""
        try:
            async with async_network_client(
                proxy_mode=self._proxy_mode, timeout=self._timeout, follow_redirects=False,
            ) as client:
                response = await client.head(self._endpoint)
        except httpx.TimeoutException as exc:
            raise JudgmentError("判断服务连接检查超时", cause=ErrorCause.TIMEOUT, retryable=True) from exc
        except httpx.HTTPError as exc:
            raise JudgmentError(f"判断服务连接失败: {exc}", cause=ErrorCause.NETWORK, retryable=True) from exc
        except ValueError as exc:
            raise JudgmentError(f"判断服务网络配置无效: {exc}", cause=ErrorCause.CONFIG, retryable=False) from exc
        # 认证/方法限制仍证明 HTTP 服务已响应，网关和过载错误不能作为恢复依据。
        if response.status_code == 407:
            raise JudgmentError("判断服务代理认证失败 (HTTP 407)", cause=ErrorCause.CONFIG, retryable=False)
        if response.status_code in (429, 451):
            raise self._http_error(response)
        if response.status_code >= 500:
            raise JudgmentError(f"判断服务暂不可达 (HTTP {response.status_code})", cause=ErrorCause.NETWORK, retryable=True)

    @staticmethod
    def _http_error(resp: httpx.Response) -> JudgmentError:
        """按状态码归因：401/403 凭据、422 参数、429/529 与 5xx 可重试。"""
        if resp.status_code == 451:
            return JudgmentError(
                "判断服务访问受限 (HTTP 451)，请检查服务商所选的直连或代理路径",
                cause=ErrorCause.NETWORK, retryable=False,
            )
        if resp.status_code == 429:
            return JudgmentError(
                "判断服务限流 (HTTP 429)", cause=ErrorCause.NETWORK, retryable=True,
                http_status=429, retry_after=retry_after_headers(resp.headers),
            )
        detail = ""
        try:
            body = resp.json()
            detail = str(body.get("detail") or body.get("error") or body)[:200] if isinstance(body, dict) else str(body)[:200]
        except ValueError:
            detail = resp.text[:200]
        if resp.status_code in (401, 403):
            return JudgmentError(
                f"System One 凭据无效 ({detail})", cause=ErrorCause.CONFIG, retryable=False
            )
        if resp.status_code in (400, 413, 422):
            return JudgmentError(
                f"System One 请求校验失败 ({detail})", cause=ErrorCause.PARAM, retryable=False
            )
        if resp.status_code >= 500:
            return JudgmentError(
                f"判断服务暂不可用 (HTTP {resp.status_code})", cause=ErrorCause.NETWORK,
                retryable=True, http_status=resp.status_code, retry_after=retry_after_headers(resp.headers),
            )
        return JudgmentError(
            f"System One 请求失败 (HTTP {resp.status_code}: {detail})",
            cause=ErrorCause.INTERNAL,
            retryable=False,
        )

    @staticmethod
    def _parse_response(
        data: Dict[str, Any], questions: Dict[str, Question]
    ) -> tuple[Dict[str, Answer], list[str], str, JudgmentUsage]:
        raw_answers = data.get("answers")
        if not isinstance(raw_answers, dict):
            raise JudgmentError(
                "System One 响应缺少 answers", cause=ErrorCause.INTERNAL, retryable=True
            )
        answers: Dict[str, Answer] = {}
        missing: list[str] = []
        errors: list[str] = []
        for qid, question in questions.items():
            raw = raw_answers.get(qid)
            try:
                if raw is None:
                    raise JudgmentError(
                        f"System One 响应缺少答案 '{qid}'", cause=ErrorCause.INTERNAL, retryable=True,
                    )
                answers[qid] = _parse_answer(question, raw, qid)
            except JudgmentError as exc:
                missing.append(qid)
                errors.append(sanitize_text(str(exc))[:300])
        if errors:
            request_id = sanitize_text(str(data.get("request_id") or ""))[:80]
            model_name = sanitize_text(str(data.get("model") or ""))[:80]
            detail = "; ".join(errors[:3])
            message = (f"System One {len(missing)}/{len(questions)} 题无效 "
                       f"[model:{model_name or '-'}][request_id:{request_id or '-'}]: {detail}")
            if not answers:
                raise JudgmentError(message, cause=ErrorCause.INTERNAL, retryable=True)
            log(message, "WARNING", tag="判断")
        try:
            usage = JudgmentUsage.model_validate(data.get("usage") or {})
        except ValidationError as exc:
            raise JudgmentError("System One 用量结构无效", cause=ErrorCause.INTERNAL, retryable=True) from exc
        return answers, missing, str(data.get("model") or ""), usage


def _parse_answer(question: Question, raw: Any, qid: str) -> Answer:
    """按题型校验答案；兼容省略 type 的服务，显式类型必须匹配。"""
    model: type[ChoiceAnswer] | type[ScoreAnswer] | type[NoulAnswer] | type[BoxAnswer]
    if isinstance(question, ChoiceQuestion):
        model = ChoiceAnswer
    elif isinstance(question, ScoreQuestion):
        model = ScoreAnswer
    elif isinstance(question, NoulQuestion):
        model = NoulAnswer
    elif isinstance(question, BoxQuestion):
        model = BoxAnswer
    else:  # pragma: no cover - 判别联合已穷尽
        raise JudgmentError(f"未知问题类型: {type(question)}", cause=ErrorCause.INTERNAL, retryable=False)
    try:
        answer = model.model_validate(raw, strict=True)
    except ValidationError as exc:
        raise JudgmentError(
            f"答案 '{qid}' 结构无效: {exc.errors()[0].get('msg', '') if exc.errors() else exc}",
            cause=ErrorCause.INTERNAL,
            retryable=True,
        ) from exc
    error = ""
    if isinstance(answer, ChoiceAnswer) and isinstance(question, ChoiceQuestion):
        error = answer.probability_error(question.criteria)
    if isinstance(answer, ScoreAnswer) and isinstance(question, ScoreQuestion):
        error = answer.rubric_error(question)
    if error:
        raise JudgmentError(f"答案 '{qid}' 无效: {error}", cause=ErrorCause.INTERNAL, retryable=True)
    return answer
