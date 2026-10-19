"""
Unit Tests for Log Quality Filter Stage

Tests false-positive elimination, shallow error detection,
and business noise filtering.
"""

import pytest
from logmind.domain.analysis.pipeline import PipelineContext
from logmind.domain.analysis.stages.quality_filter import (
    LogQualityFilterStage,
    _extract_message_level,
    _has_real_error_indicator,
)


class TestMessageLevelExtraction:
    """Tests for extracting log levels from message content."""

    def test_bracket_error(self):
        assert _extract_message_level("[ERROR] Something failed") == "ERROR"

    def test_bracket_warn(self):
        assert _extract_message_level("[WARN] Low disk space") == "WARN"

    def test_bracket_info(self):
        assert _extract_message_level("[INFO] Service started") == "INFO"

    def test_nlog_format(self):
        line = "2024-04-23 10:00:00,123 [worker-1] DEBUG App.Core.CacheManager - Cache hit"
        assert _extract_message_level(line) == "DEBUG"

    def test_nlog_error(self):
        line = "2024-04-23 10:00:00,123 [155] ERROR App.Core.UserService - Failed"
        assert _extract_message_level(line) == "ERROR"

    def test_java_logback_format(self):
        line = "[2024-04-23 10:00:00.123] [main] [FATAL] Application crashed"
        assert _extract_message_level(line) == "FATAL"

    def test_no_level_found(self):
        assert _extract_message_level("Just a plain message") is None

    def test_case_insensitive(self):
        assert _extract_message_level("[error] lowercase") == "ERROR"


class TestRealErrorIndicator:
    """Tests for detecting real error content vs noise."""

    def test_java_exception(self):
        assert _has_real_error_indicator("java.lang.NullPointerException") is True

    def test_csharp_exception(self):
        assert _has_real_error_indicator("System.NullReferenceException") is True

    def test_timeout_keyword(self):
        assert _has_real_error_indicator("Connection timed out after 30s") is True

    def test_http_500(self):
        assert _has_real_error_indicator("HTTP 500 Internal Server Error") is True

    def test_chinese_fault(self):
        assert _has_real_error_indicator("数据库连接超时") is True
        assert _has_real_error_indicator("服务异常") is True

    def test_normal_info_not_error(self):
        assert _has_real_error_indicator("User logged in successfully") is False

    def test_stack_frame(self):
        assert _has_real_error_indicator("at com.example.Foo.bar(Foo.java:10)") is True


class TestBusinessNoise:
    """Tests for business operation noise filtering."""

    def test_success_response_is_noise(self):
        stage = LogQualityFilterStage()
        assert stage._is_business_noise('{"status": true, "message": "获取成功"}') is True

    def test_error_response_not_noise(self):
        stage = LogQualityFilterStage()
        assert stage._is_business_noise('{"status": true, "Exception": "NullRef"}') is False

    def test_normal_log_not_noise(self):
        stage = LogQualityFilterStage()
        assert stage._is_business_noise("[ERROR] Database connection failed") is False

    def test_qrcode_success_response_is_noise(self):
        stage = LogQualityFilterStage()
        line = (
            '[2026-05-11T13:50:21Z] [INFO] [domain:stage-securityv5-qrcode.example.com] '
            '2026-05-11 21:03:00.529 [http-nio-8081-exec-37] INFO '
            'com.example.securityv5.service.InterfaceQrCodeService '
            '- 通知游戏二维码验证结果结束：{"description":"QrCode login runtime successfully set.",'
            '"errorCode":0,"requestIndex":0}'
        )
        assert stage._is_business_noise(line) is True

    def test_charge_success_process_result_is_noise(self):
        stage = LogQualityFilterStage()
        line = (
            "[2026-05-29 15:09:56] [INFO] [domain:stage-billing-change.example.com] "
            "2026-05-29 15:09:53.406 [http-nio-8081-exec-7] INFO "
            "com.example.stage.billing.change.game.WDGameCharge [WDGameCharge.charge] - "
            "问道兑换元宝[订单=R260529150936039315920247652]"
            "结果ProcessResult[description='Account successfully charged', "
            "errorCode=0, requestIndex=0]"
        )
        assert stage._is_business_noise(line) is True

    def test_charge_success_result_bean_is_noise(self):
        stage = LogQualityFilterStage()
        line = (
            "[2026-05-29 15:09:56] [INFO] [domain:stage-billing-change.example.com] "
            "2026-05-29 15:09:53.406 [http-nio-8081-exec-7] INFO "
            "com.example.stage.billing.change.service.ChangeService [ChangeService.changeGameNew] - "
            "调用游戏接口发元宝[changeGameNew]账号=YH793999202|"
            "兑换订单=R260529150936039315920247652"
            "游戏兑换结果ResultBean(success=true, message=, error=, data=成功)"
        )
        assert stage._is_business_noise(line) is True


class TestShallowError:
    """Tests for detecting misused log.error() calls."""

    def test_error_without_real_indicator(self):
        stage = LogQualityFilterStage()
        # An [ERROR] log that's just a routine message
        assert stage._is_shallow_error("[ERROR] User preference updated successfully") is True

    def test_error_with_exception_not_shallow(self):
        stage = LogQualityFilterStage()
        assert stage._is_shallow_error("[ERROR] NullPointerException at service") is False

    def test_warn_level_not_shallow(self):
        stage = LogQualityFilterStage()
        # Shallow error detection only applies to ERROR level
        assert stage._is_shallow_error("[WARN] Something happened") is False

    def test_info_level_not_shallow(self):
        stage = LogQualityFilterStage()
        assert stage._is_shallow_error("[INFO] Service started") is False


@pytest.mark.asyncio
async def test_quality_filter_removes_success_info_and_updates_count():
    stage = LogQualityFilterStage()
    line = (
        '[2026-05-11T13:50:21Z] [INFO] [domain:stage-securityv5-qrcode.example.com] '
        '2026-05-11 21:03:00.529 [http-nio-8081-exec-37] INFO '
        'com.example.game.service.GameService - 取消账号：foo 解除元宝锁交易锁定结果为：'
        '<?xml version="1.0" ?><return ErrorCode="0" Description="QrCode login runtime successfully set."/>'
    )
    ctx = PipelineContext(
        tenant_id="t1",
        task_id="task-1",
        business_line_id="biz-1",
        severity_threshold="info",
        raw_logs=[{"message": "raw"}],
        processed_logs=line,
        log_count=1,
    )

    result = await stage.execute(ctx)

    assert result.processed_logs == ""
    assert result.log_count == 0
    assert result.log_metadata.get("all_logs_filtered") is True


@pytest.mark.asyncio
async def test_multiline_event_header_not_decapitated_and_occurrences_preserved():
    stage = LogQualityFilterStage()
    noisy_info = (
        "[2026-10-19T06:00:00Z] [INFO] [domain:ekey.module.example.com] "
        '{"status": true, "message": "获取成功"}'
    )
    multiline_error = (
        "[2026-10-19T06:00:01Z] [ERROR] [domain:ekey.module.example.com] [occurrences:25] "
        "调用http://qiankunsuo.in/cbsite/authsys/api/verify\n"
        "System.Net.WebException: The remote name could not be resolved: 'qiankunsuo.in'\n"
        "   at System.Net.HttpWebRequest.GetResponse()"
    )
    ctx = PipelineContext(
        tenant_id="t1",
        task_id="task-2",
        business_line_id="biz-1",
        severity_threshold="error",
        raw_logs=[{"message": "raw1"}, {"message": "raw2"}],
        processed_logs=f"{noisy_info}\n{multiline_error}",
        log_count=26,
    )

    result = await stage.execute(ctx)

    assert "[occurrences:25]" in result.processed_logs
    assert "System.Net.WebException" in result.processed_logs
    assert result.log_count == 25


def test_chinese_fault_error_not_treated_as_shallow_error():
    stage = LogQualityFilterStage()
    assert stage._is_shallow_error("[ERROR] 超时时间已到。在操作完成之前超时时间已过或服务器未响应。") is False
    assert stage._is_shallow_error("[ERROR] 执行错误:INSERT INTO interface_verify_sms_log") is False

