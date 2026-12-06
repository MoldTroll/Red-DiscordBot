"""오너 명령과 설정 CLI가 같은 월간 예산 정책을 조회하고 변경한다."""

import discord

from .budget import BudgetError, BudgetLedger


def budget_report(ledger: BudgetLedger, action: str, *values) -> dict:
    if action == "limit":
        ledger.set_limit(*values)
    elif action == "usd":
        (amount,) = values
        ledger.set_dollar_limit(None if amount.lower() == "off" else amount)
    elif action == "price":
        ledger.set_price(*values)
    elif action != "usage":
        raise BudgetError("지원하지 않는 예산 명령입니다.")
    report = ledger.report()
    report["voicechat_loaded_count"] = len(report["live"])
    if report["dollar_limit"] is not None and report["totals"]["unpriced"]:
        report["dollar_notice"] = (
            "이번 달에 금액을 산정할 수 없는 요청이 있어 새 GPT 요청이 차단됩니다. "
            "usd off로 달러 상한을 꺼도 요청 횟수 설정은 그대로 유지됩니다. "
            "다음 UTC 월이 시작되기 전에 사용할 모델 단가를 입력하세요."
        )
    return report


def _label(value: str) -> str:
    return discord.utils.escape_markdown(" ".join(value.split()))


def _usage_line(usage: dict) -> str:
    cached = f"캐시 {usage['cached_tokens']:,}"
    if usage["unknown_cached"]:
        cached += f", 캐시 미보고 {usage['unknown_cached']:,}건"
    tokens = f"입력 {usage['input_tokens']:,}({cached}) · 출력 {usage['output_tokens']:,} 토큰"
    if usage["unpriced"] and usage["unpriced"] == usage["requests"]:
        cost = "금액 미산정"
    else:
        cost = f"단가 적용 소계 ${usage['known_usd']}"
    if usage["unpriced"]:
        cost += f" · 금액 미확정 {usage['unpriced']:,}건"
    if usage["held_usd"] != "0":
        cost += f" · 예약 ${usage['held_usd']}"
    return (
        f"{usage['requests']:,}회 · {tokens} · 사용량 미확인 {usage['unknown_usage']:,}건"
        f"(진행 중 {usage['pending']:,}) · {cost}"
    )


def format_budget(report: dict, *, detailed: bool) -> str:
    totals = report["totals"]
    limit = report["limit"]
    suffix = "회 · 무제한" if limit is None else f"/{limit:,}회"
    lines = [
        f"{report['month']} UTC · 그룹 {_label(report['group'])} · "
        f"GPT 요청 {totals['requests']:,}{suffix}"
    ]
    if not detailed:
        return lines[0]

    live = report["live"]
    members = ", ".join(_label(name) for name in live)
    cap = report["dollar_limit"]
    lines.extend(
        [
            f"VoiceChat을 로드한 인스턴스 {len(live)}개" + (f" · {members}" if members else ""),
            "월 달러 상한 " + ("꺼짐" if cap is None else f"${cap}"),
            "전체 · " + _usage_line(totals),
        ]
    )
    if "dollar_notice" in report:
        lines.append(report["dollar_notice"])
    for name, usage in report["instances"].items():
        lines.append(f"인스턴스 {_label(name)} · {_usage_line(usage)}")
    for model, usage in report["models"].items():
        lines.append(f"모델 {_label(model)} · {_usage_line(usage)}")
    for model, price in report["prices"].items():
        lines.append(
            f"{_label(model)} 백만 토큰당 단가 · 입력 ${price['input']} · "
            f"캐시 입력 ${price['cached']} · 출력 ${price['output']}"
        )
    return "\n".join(lines)
