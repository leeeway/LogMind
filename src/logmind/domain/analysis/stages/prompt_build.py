"""
Prompt Build Stage — Assemble AI prompt from template + variables

Stage 4 of the analysis pipeline.
"""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from logmind.core.logging import get_logger
from logmind.domain.analysis.pipeline import PipelineContext, PipelineStage

logger = get_logger(__name__)

_DISPLAY_TZ = ZoneInfo("Asia/Shanghai")


def _fmt_beijing(dt: datetime | None) -> str:
    """Format a datetime in Asia/Shanghai for prompt display."""
    if dt is None:
        return "未知"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")


class PromptBuildStage(PipelineStage):
    """Assemble the final prompt from template + variables."""

    name = "prompt_build"

    def __init__(self, prompt_engine, prompt_repo):
        self.prompt_engine = prompt_engine
        self.prompt_repo = prompt_repo

    async def execute(self, ctx: PipelineContext) -> PipelineContext:
        from sqlalchemy import select
        from logmind.core.database import get_db_context
        from logmind.domain.prompt.models import PromptTemplate

        template = None
        try:
            async with get_db_context() as session:
                target_category = "log_analysis"
                if ctx.has_stack_traces:
                    target_category = "stack_trace_analysis"

                if ctx.prompt_template_id:
                    template = await self.prompt_repo.get_by_id(
                        session, ctx.prompt_template_id, tenant_id=ctx.tenant_id
                    )
                else:
                    stmt = select(PromptTemplate).where(
                        PromptTemplate.tenant_id == ctx.tenant_id,
                        PromptTemplate.category == target_category,
                        PromptTemplate.is_default == True,
                        PromptTemplate.is_active == True,
                    ).limit(1)
                    result = await session.execute(stmt)
                    template = result.scalar_one_or_none()

                    if not template and target_category != "log_analysis":
                        stmt = select(PromptTemplate).where(
                            PromptTemplate.tenant_id == ctx.tenant_id,
                            PromptTemplate.category == "log_analysis",
                            PromptTemplate.is_default == True,
                            PromptTemplate.is_active == True,
                        ).limit(1)
                        result = await session.execute(stmt)
                        template = result.scalar_one_or_none()

                if template:
                    variables = {
                        "business_line": ctx.business_line_name,
                        "service_name": ctx.business_line_name,
                        "time_range": f"{_fmt_beijing(ctx.time_from)} ~ {_fmt_beijing(ctx.time_to)}",
                        "namespace": "",
                        "logs": ctx.processed_logs,
                        "log_count": ctx.log_count,
                        "rag_context": ctx.rag_context,
                        "domain": ctx.domain,
                        "branch": ctx.branch,
                        "image_version": ctx.image_version,
                        "host_name": ctx.host_name,
                        "language": ctx.language,
                        "has_stack_traces": ctx.has_stack_traces,
                    }

                    ctx.system_prompt, ctx.user_prompt = self.prompt_engine.render(
                        template, variables
                    )
                    ctx.prompt_template_id = template.id
        except Exception as e:
            logger.warning(
                "prompt_template_build_failed",
                task_id=ctx.task_id,
                tenant_id=ctx.tenant_id,
                prompt_template_id=ctx.prompt_template_id,
                error=str(e),
            )

        if not ctx.system_prompt or not ctx.user_prompt:
            ctx.system_prompt = _fallback_system_prompt(ctx)
            ctx.user_prompt = _fallback_user_prompt(ctx)
            ctx.prompt_template_id = getattr(template, "id", "") or ""
            logger.info("prompt_build_fallback_used", task_id=ctx.task_id)

        if ctx.full_log_analysis:
            ctx.user_prompt += """

## 全量日志分析模式
本次输入覆盖所选时间范围内的全部日志级别。请结合 INFO/DEBUG 的请求路径与状态变化、
WARN/ERROR/CRITICAL 的异常信号进行完整时序分析；不要只罗列错误日志。需要总结正常运行阶段、
异常起点、影响范围、恢复情况，并明确区分背景日志与根因证据。"""

        if ctx.full_log_analysis or ctx.language == "csharp":
            ctx.system_prompt += """

## 告警证据硬规则
- content 必须非空。
- warning/critical 只能用于存在明确正向故障证据的结论，例如具体 Exception、失败/超时、
  5xx、连接拒绝、OOM，且应提供对应 source_log_refs。
- source_log_refs 只能放在独立字段中，禁止在 content 正文重复输出字段名和引用列表。
- C# Windows 路径在 content 中使用正斜杠（如 D:/WebCache/file.json），避免 JSON 转义丢失。
- 仅有错误率变点、日志数量增加或“无法确认原因”，但没有对应失败日志时，severity 必须为 info。
- 没有真实异常时只输出一句简短运行摘要；禁止枚举“未发现”的异常类型，禁止猜测根因。"""
            ctx.system_prompt += """
- 低频异常不能仅因次数少降为正常；区分单次业务失败与全站不可用。
- 概括业务动作、异常类型、首个业务方法、出现次数和时间，并给出可验证的下一步。
- NullReferenceException 出现在 Newtonsoft.Json 堆栈，只能证明该调用抛错；
  不得未经证据断言响应为空、SDK缺陷、版本冲突或数据库故障。
- 知识库/历史经验是排查线索而非当前根因证据；引用时注明来源及适用条件。"""

        # Deterministic RAG preload: inject into user_prompt so that system_prompt
        # remains 100% stable and byte-identical across all tasks for 12h KV cache hits.
        if (
            ctx.rag_context
            and ctx.rag_context not in ctx.system_prompt
            and ctx.rag_context not in ctx.user_prompt
        ):
            ctx.user_prompt += (
                "\n\n## 内部知识库预检索结果\n"
                + ctx.rag_context
            )
        if ctx.rag_context:
            ctx.log_metadata["knowledge_context_injected"] = True
            ctx.log_metadata["knowledge_sources"] = ctx.rag_sources[:10]

        # Inject business line intelligence profile into user_prompt (preserves static system_prompt)
        try:
            from logmind.domain.analysis.business_profile import build_profile_context
            profile = await build_profile_context(ctx.business_line_id)
            if profile:
                ctx.user_prompt = ctx.user_prompt + "\n\n" + profile
                if "自学习业务画像" not in ctx.rag_sources:
                    ctx.rag_sources.append("自学习业务画像")
                ctx.log_metadata["business_profile_injected"] = True
                logger.info("business_profile_injected",
                            business_line_id=ctx.business_line_id,
                            profile_length=len(profile), task_id=ctx.task_id)
        except Exception as e:
            logger.warning("business_profile_inject_failed", error=str(e))

        # Inject extracted downstream failure targets (explicit blame attribution)
        downstream_targets = ctx.log_metadata.get("downstream_targets") or []
        if downstream_targets:
            ds_lines = [
                "\n\n## 下游依赖调用异常（自动识别）",
                "日志中检测到当前服务调用以下下游依赖失败（返回 5xx/超时/连接异常）：",
            ]
            for idx, item in enumerate(downstream_targets[:5], 1):
                detail_parts = []
                if item.get("status"):
                    detail_parts.append(f"HTTP {item['status']}")
                if item.get("client"):
                    detail_parts.append(item["client"])
                if item.get("reason") and str(item["reason"]) not in " ".join(detail_parts):
                    detail_parts.append(str(item["reason"]))
                detail_str = f" ({', '.join(detail_parts)})" if detail_parts else ""
                ds_lines.append(
                    f"  {idx}. {item.get('target_label', '')}{detail_str} — 出现 {item.get('count', 1)} 次"
                )
            ds_lines.append(
                "\n**归因要求**：请明确区分「当前服务自身代码故障」与「下游依赖异常导致当前服务受牵连」；"
                "若根因来自下游 5xx/超时/非JSON错误页，必须在 content 与 root_cause 中直接点出下游目标地址"
                "及关联到的下游报错根因（如有更深层依赖如 reginfo 等请一并指出），不要误判为当前服务自身 Bug。"
            )
            ctx.user_prompt = ctx.user_prompt + "\n".join(ds_lines)

        # Inject cross-service correlation context
        if ctx.correlated_errors:
            correlation_lines = ["\n\n## 跨服务关联异常\n以下关联服务在同一时间窗口内也出现了错误，请综合分析是否存在级联故障：\n"]
            for ce in ctx.correlated_errors:
                direction_label = "上游服务" if ce["direction"] == "upstream" else "下游服务"
                correlation_lines.append(f"### {direction_label}: {ce['service_name']} ({ce['error_count']} 条错误)")
                for i, sample in enumerate(ce.get("error_samples", [])[:3], 1):
                    correlation_lines.append(f"  {i}. {sample}")
                correlation_lines.append("")
            correlation_text = "\n".join(correlation_lines)
            ctx.user_prompt = ctx.user_prompt + correlation_text
            logger.info(
                "cross_service_context_injected",
                correlated_services=len(ctx.correlated_errors),
                task_id=ctx.task_id,
            )
        # Inject change-point detection context
        if ctx.change_points:
            cp_lines = [
                "\n\n## 错误率变点检测",
                f"整体趋势: **{ctx.error_rate_trend}**\n",
                "以下时间点检测到统计显著的错误率突变：\n",
            ]
            for cp in ctx.change_points[:5]:  # Cap at 5 most significant
                cp_lines.append(
                    f"- **{cp['timestamp']}**: 错误率从 {cp['before_rate']}/min "
                    f"突增到 {cp['after_rate']}/min "
                    f"(z-score={cp['z_score']}, 当前桶={cp['bucket_count']}条)"
                )
            cp_lines.append(
                "\n请结合以上错误率变化分析是否与部署、配置变更或流量突增有关。"
            )
            ctx.user_prompt = ctx.user_prompt + "\n".join(cp_lines)
            logger.info(
                "change_point_context_injected",
                points=len(ctx.change_points),
                trend=ctx.error_rate_trend,
                task_id=ctx.task_id,
            )
        elif ctx.error_rate_trend and ctx.error_rate_trend != "unknown":
            # Even without spikes, inject trend info
            ctx.user_prompt = ctx.user_prompt + (
                f"\n\n## 错误率趋势\n整体趋势: **{ctx.error_rate_trend}**（无显著突变点）"
            )

        logger.info("prompt_built", template_id=ctx.prompt_template_id, task_id=ctx.task_id)
        return ctx


def _fallback_system_prompt(ctx: PipelineContext) -> str:
    lang_desc = {"java": "Java/Spring Boot", "csharp": "C#/.NET",
                 "python": "Python", "go": "Go", "other": ""}
    tech_stack = lang_desc.get(ctx.language, "")
    tech_hint = f"（技术栈: {tech_stack}）" if tech_stack else ""

    base = f"""你是一名资深 SRE 工程师和日志分析专家。
分析应用服务日志{tech_hint}，识别错误模式、异常趋势并给出根因分析。

## 输出要求
请以 JSON 数组格式输出，每个元素包含：
- result_type: "anomaly" | "root_cause" | "suggestion"
- severity: "critical" | "warning" | "info"
- content: 精简的问题现象与影响（不超过 100 字，禁止在 content 中贴大段日志、重复推测或冗长铺陈背景）
- confidence_score: 置信度 0.0~1.0
- root_cause: (强烈建议) 一句话说明最可能根因（不超过 60 字），便于告警通知直接定位。
- root_service: (强烈建议) 发生异常的最具体位置/服务/组件名（如类名、方法名或微服务名，例如 QualityCheckConverter.batchQueryCompanyNames）；如果未知则留空。
- root_cause_candidates: (强烈建议) 根因候选数组，每项包含 title/service/reason/score。
- source_log_refs: (强烈建议) 支撑结论的原始日志引用或关键日志短句数组，最多 5 条。
- next_verifications: (强烈建议) 值班同学下一步验证动作数组，最多 2 条（每条不超过 40 字）。
- error_signals: (可选) 从日志中识别出的关键错误信号短语列表。
- experience_rule: (可选) 一条可复用的分析经验规则。

source_log_refs 只能出现在独立字段中，禁止在 content 正文重复该字段名或引用列表。
C# Windows 路径请使用正斜杠（如 D:/WebCache/file.json），避免 JSON 转义导致路径分隔符丢失。

## 重要: 业务噪声识别
分析日志时，请先判断是否为以下类型的「业务流程日志」（非真实系统/基础设施故障）:
1. **用户侧错误**: 账号密码错误、验证码过期/错误、参数校验失败、登录连续失败限制
2. **业务流控**: 短信渠道不可用、频率限制、限流降级、服务维护中
3. **业务校验失败**: 余额不足、库存不足、权限不足、数据不存在
4. **幂等/重复操作**: 重复提交、重复请求、订单已存在
5. **业务结果日志**: 接口返回 success=false 但原因是业务逻辑（非系统异常）

如果判定日志主要为业务噪声（非系统故障），请：
- 将 severity 设为 "info"
- 添加字段 noise_classification: "business_noise"
- 添加字段 noise_category: "<类别>" (如 auth_flow / sms_flow / biz_validation / rate_limit)
- 添加字段 noise_reason: "<一句话说明为什么这不是故障>"

⚠️ 注意区分: 如果日志中包含 Exception 堆栈、连接超时、OOM、5xx 状态码等基础设施信号，
即使同时包含"密码错误"等关键词，也应视为真实故障（如数据库连接密码配置错误）。

## 重要规则
1. 只输出 JSON 数组，不要输出其他内容。
2. 数组中必须至少包含一个元素。
3. 即使日志中没有严重问题，也请输出至少一条 info 级别的总结。
4. 对相同类型的错误请合并分析，说明出现频率和影响范围。
5. 对于 severity 为 critical 或 warning 的结果，务必提供 error_signals 和 experience_rule 字段。
6. 对于业务噪声日志，务必提供 noise_classification、noise_category、noise_reason 字段。
7. **严禁输出否定套话罗列**：在输出分析结论时，严禁使用“未发现 A、B、C 等严重问题”的否定套话进行冗长罗列（如严禁写“未发现 DataIntegrityViolationException、SQL 数据截断、核心表写入失败...”）。若无严重异常，直接说明实际日志状态，切勿复述抄写未出现的异常名称。
8. **摘要必须精简聚焦**：content 严禁大段贴原始日志或写长篇论述，必须凝练为一到两句说明故障现象；异常发生的位置（类/方法/服务）写在 root_service 字段中，根因概括写在 root_cause 字段中。"""

    if ctx.has_stack_traces:
        if ctx.language == "csharp":
            base += """

## .NET 堆栈异常分析指引
- 追踪 InnerException 链，找到最内层根因异常
- 重点关注应用自身业务命名空间下的异常代码
- 区分业务代码异常 vs 框架异常（System.*, Microsoft.*）
- 对 NullReferenceException 分析可能的空引用来源
- 关注数据库操作异常（SqlException、连接池耗尽等）
- 合并相同异常类的多次出现，统计频率
- 给出具体的代码修复建议（涉及的类名和方法）"""
        else:
            base += """

## Java 堆栈异常分析指引
- 重点关注 Caused by 链，找到根因异常
- 区分项目自身业务包代码异常和框架异常（Spring、MyBatis 等）
- 对 NullPointerException 类分析可能的空值来源
- 合并相同异常类的多次出现，统计频率
- 给出具体的代码修复建议（涉及的类名和方法）"""

    return base


def _fallback_user_prompt(ctx: PipelineContext) -> str:
    lang_names = {"java": "Java", "csharp": "C#/.NET", "python": "Python", "go": "Go"}
    context_lines = [
        f"- 业务线: {ctx.business_line_name}",
        f"- 时间范围: {_fmt_beijing(ctx.time_from)} ~ {_fmt_beijing(ctx.time_to)}",
        f"- 日志数量: {ctx.log_count}",
    ]
    if ctx.language in lang_names:
        context_lines.append(f"- 开发语言: {lang_names[ctx.language]}")
    if ctx.domain:
        context_lines.append(f"- 站点域名: {ctx.domain}")
    if ctx.branch:
        context_lines.append(f"- 代码分支: {ctx.branch}")
    if ctx.image_version:
        context_lines.append(f"- 镜像版本: {ctx.image_version}")
    if ctx.host_name:
        context_lines.append(f"- 主机名: {ctx.host_name}")

    context_str = "\n".join(context_lines)
    return f"""## 分析上下文
{context_str}

## 日志内容
```
{ctx.processed_logs}
```

请全面分析以上日志中的所有错误模式和异常趋势，输出 JSON 数组格式的分析结果。"""
